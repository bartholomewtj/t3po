"""Workspace configuration (`config.json`), timezone resolution, and T3 path discovery."""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python 3.10+ always has zoneinfo
    ZoneInfo = None  # type: ignore[assignment]
    ZoneInfoNotFoundError = Exception  # type: ignore[misc,assignment]

from . import __version__
from .core import BOT_SLUG_RE, normalize_hhmm, read_text, write_atomic

CONFIG_FILENAME = "config.json"
DEFAULT_WORKSPACE_DIRNAME = "t3po-bots"
DEFAULT_SECRETS_SUBDIR = ".t3po/secrets"
DEFAULT_ENGINE_SUBDIR = ".t3po/engine"

DEFAULT_HARD_LIMITS: list[str] = [
    "No automatic pull requests. Suggested PRs go to the router for review.",
    "Email bots never send, reply, forward, trash, or mark spam.",
    "Never spend money, make purchases, sign up for services, or submit applications without explicit approval.",
    "Never make production changes, deploys, or destructive deletes without explicit approval.",
    "Never print, paste, or log secret values, webhook URLs, tokens, one-time codes, or passwords.",
    "Never type a password that came from chat or solve CAPTCHAs/anti-bot gates.",
]

DEFAULT_DIGEST_SLOTS: list[dict[str, str]] = [
    {"id": "DG-1", "time": "08:30", "title": "Morning digest"},
    {"id": "DG-2", "time": "13:00", "title": "Midday digest"},
    {"id": "DG-3", "time": "18:30", "title": "Evening digest"},
]

_OFFSET_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.I)


def default_engine_path() -> Path:
    """Resolve the root directory of this t3po checkout."""
    return Path(__file__).resolve().parents[2]


def default_secrets_dir() -> Path:
    env = os.environ.get("T3PO_SECRETS_DIR")
    if env:
        return Path(env).expanduser()
    return Path.home() / ".t3po" / "secrets"


def default_workspace_root() -> Path:
    env = os.environ.get("T3PO_ROOT")
    if env:
        return Path(env).expanduser()
    return Path.home() / DEFAULT_WORKSPACE_DIRNAME


def detect_t3_db_candidates() -> list[Path]:
    """Ordered candidate locations for T3 Code's `statev2.sqlite` across OSes."""
    out: list[Path] = []
    for key in ("T3_DB", "T3_STATE_DB"):
        v = os.environ.get(key)
        if v:
            out.append(Path(v).expanduser())
    home = Path.home()
    out.append(home / ".t3" / "userdata" / "statev2.sqlite")
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            out.append(Path(appdata) / "t3" / "userdata" / "statev2.sqlite")
    elif sys.platform == "darwin":
        out.append(home / "Library" / "Application Support" / "t3" / "userdata" / "statev2.sqlite")
    else:
        xdg = os.environ.get("XDG_DATA_HOME")
        if xdg:
            out.append(Path(xdg) / "t3" / "userdata" / "statev2.sqlite")
        out.append(home / ".local" / "share" / "t3" / "userdata" / "statev2.sqlite")
    # Deduplicate preserving order
    deduped: list[Path] = []
    seen: set[str] = set()
    for p in out:
        s = str(p)
        if s not in seen:
            seen.add(s)
            deduped.append(p)
    return deduped


def resolve_t3_db_path(cfg: dict[str, Any] | None = None) -> Path:
    """Resolve the T3 `statev2.sqlite` path (env override > config > existing candidate > default)."""
    for key in ("T3_DB", "T3_STATE_DB"):
        v = os.environ.get(key)
        if v:
            return Path(v).expanduser()
    if cfg:
        configured = str(((cfg.get("t3") or {}).get("db_path")) or "").strip()
        if configured:
            return Path(configured).expanduser()
    candidates = detect_t3_db_candidates()
    for cand in candidates:
        if cand.is_file():
            return cand
    return candidates[0]


def detect_local_tz_info() -> dict[str, str]:
    """Detect system local timezone name and current UTC offset with zero external deps."""
    now = dt.datetime.now().astimezone()
    off = now.utcoffset() or dt.timedelta(0)
    total_min = int(off.total_seconds() // 60)
    sign = "+" if total_min >= 0 else "-"
    hh, mm = divmod(abs(total_min), 60)
    offset_str = f"{sign}{hh:02d}:{mm:02d}"
    tz_label = now.tzname() or f"UTC{offset_str}"
    return {"label": tz_label, "offset": offset_str}


def zoneinfo_available() -> bool:
    """Return True if stdlib `zoneinfo` can load IANA zones in this interpreter."""
    if ZoneInfo is None:
        return False
    try:
        ZoneInfo("UTC")
        return True
    except ZoneInfoNotFoundError:
        return False


def timezone_warning(tz_spec: str | None) -> str:
    """Return a user-facing warning if an explicit IANA timezone cannot be loaded (e.g. Windows python -I without tzdata)."""
    spec = (tz_spec or "local").strip()
    if not spec or spec.lower() == "local" or spec.upper() in ("UTC", "Z", "GMT") or _OFFSET_RE.match(spec):
        return ""
    if ZoneInfo is not None:
        try:
            ZoneInfo(spec)
            return ""
        except ZoneInfoNotFoundError:
            pass
    off = detect_local_tz_info()["offset"]
    return (
        f"IANA timezone {spec!r} could not be loaded (no system tzdata available under python -I); "
        f"falling back to local offset ({off}). On Windows, use 'local' or an explicit UTC offset like '+10:00' or '-05:00'."
    )


def parse_timezone(tz_spec: str | None) -> dt.tzinfo:
    """Resolve 'local', an IANA timezone name, or a fixed UTC offset into a tzinfo.

    On Windows without the optional `tzdata` package, falls back cleanly to system local time
    when an IANA name cannot be loaded so t3po stays 100% stdlib-only.
    """
    spec = (tz_spec or "local").strip()
    if not spec or spec.lower() == "local":
        return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc
    if spec.upper() in ("UTC", "Z", "GMT"):
        return dt.timezone.utc
    m = _OFFSET_RE.match(spec)
    if m:
        sign = 1 if m.group(1) == "+" else -1
        hh = int(m.group(2))
        mm = int(m.group(3) or "0")
        if hh <= 23 and mm <= 59:
            return dt.timezone(dt.timedelta(hours=sign * hh, minutes=sign * mm))
    if ZoneInfo is not None:
        try:
            return ZoneInfo(spec)
        except ZoneInfoNotFoundError:
            pass
    # Fallback to local OS tzinfo if IANA database is unavailable (e.g., Windows without tzdata).
    return dt.datetime.now().astimezone().tzinfo or dt.timezone.utc


def resolve_tz(cfg: dict[str, Any] | None = None) -> dt.tzinfo:
    tz_name = (cfg or {}).get("timezone") or "local"
    tz = parse_timezone(tz_name)
    # If config supplied a fallback_utc_offset and ZoneInfo wasn't available for an explicit IANA string:
    if (
        tz_name
        and tz_name.lower() != "local"
        and tz_name.upper() not in ("UTC", "Z", "GMT")
        and not _OFFSET_RE.match(tz_name)
        and ZoneInfo is not None
    ):
        try:
            ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            fb = (cfg or {}).get("timezone_fallback_offset")
            if fb:
                return parse_timezone(fb)
    return tz


def to_local_dt(t: dt.datetime, cfg: dict[str, Any] | None = None) -> dt.datetime:
    """Convert an aware datetime to the workspace's configured timezone (dynamically honoring OS DST for 'local')."""
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    tz_name = str((cfg or {}).get("timezone") or "local").strip()
    if not tz_name or tz_name.lower() == "local":
        # astimezone(None) uses the OS local timezone rules for the specific instant (DST-aware!).
        return t.astimezone()
    return t.astimezone(resolve_tz(cfg))


def now_local(cfg: dict[str, Any] | None = None) -> dt.datetime:
    return to_local_dt(dt.datetime.now(dt.timezone.utc), cfg)


def _pythonw_for(py_exe: str) -> str:
    p = Path(py_exe)
    if sys.platform == "win32" and p.name.lower() == "python.exe":
        cand = p.with_name("pythonw.exe")
        if cand.is_file():
            return str(cand)
    return py_exe


def default_config(
    *,
    owner_name: str = "Owner",
    router_name: str = "t3po",
    router_slug: str = "router",
    timezone: str = "local",
    scheduler_mode: str = "os",
    engine_path: Path | str | None = None,
    secrets_dir: Path | str | None = None,
    t3_db_path: str = "",
    t3_env_id: str = "",
    shadow_mode_default: bool = True,
    auto_settle: bool = True,
    quiet_hours_enabled: bool = True,
    quiet_from: str = "22:00",
    quiet_until: str = "07:00",
    digest_slots: list[dict[str, str]] | None = None,
    health_time: str = "07:30",
    concurrency_cap: int = 2,
    python_path: str | None = None,
) -> dict[str, Any]:
    if not BOT_SLUG_RE.match(router_slug):
        raise ValueError(f"invalid router slug: {router_slug!r}")
    if scheduler_mode not in ("os", "t3-only"):
        raise ValueError(f"scheduler_mode must be 'os' or 't3-only', got {scheduler_mode!r}")
    if not quiet_hours_enabled:
        if not (quiet_from or "").strip():
            quiet_from = "22:00"
        if not (quiet_until or "").strip():
            quiet_until = "07:00"
    quiet_from = normalize_hhmm(quiet_from, field_name="quiet_from")
    quiet_until = normalize_hhmm(quiet_until, field_name="quiet_until")
    health_time = normalize_hhmm(health_time, field_name="health_time")
    py = python_path or sys.executable
    eng = str(Path(engine_path).resolve()) if engine_path else str(default_engine_path())
    sdir = str(Path(secrets_dir).expanduser()) if secrets_dir else str(default_secrets_dir())
    local_tz = detect_local_tz_info()
    slots = copy.deepcopy(digest_slots) if digest_slots is not None else copy.deepcopy(DEFAULT_DIGEST_SLOTS)
    for item in slots:
        if isinstance(item, dict) and item.get("time"):
            item["time"] = normalize_hhmm(str(item["time"]), field_name="digest slot")

    return {
        "schema_version": 1,
        "engine_version": __version__,
        "engine_path": eng,
        "python_path": py,
        "pythonw_path": _pythonw_for(py),
        "secrets_dir": sdir,
        "timezone": timezone,
        "timezone_fallback_offset": local_tz["offset"],
        "owner": {
            "name": owner_name,
            "todo_prefix": "Action:",
        },
        "router": {
            "slug": router_slug,
            "name": router_name,
            "project_title": f"{router_name} (Router)",
            "thread_id": "",
            "project_id": "",
            "model": "",
        },
        "t3": {
            "db_path": t3_db_path,
            "env_id": t3_env_id,
            "app_url": "https://app.t3.codes",
        },
        "scheduler": {
            "mode": scheduler_mode,
            "dispatch_interval_min": 2,
            "health_time": health_time,
            "digest_slots": slots,
            "dashboard_times": ["11:00", "16:00"],
        },
        "policy": {
            "shadow_mode_default": bool(shadow_mode_default),
            "shadow_runs_required": 3,
            "auto_settle": bool(auto_settle),
            "auto_settle_min_idle_min": 5,
            "hard_limits": list(DEFAULT_HARD_LIMITS),
            "standing_approvals": [],
        },
        "admission": {
            "quiet_hours_enabled": bool(quiet_hours_enabled),
            "quiet_from": quiet_from,
            "quiet_until": quiet_until,
            "concurrency_cap": int(concurrency_cap),
            "concurrency_windows": [],
            "ram_gate_enabled": True,
            "normal_commit_max": 0.85,
            "normal_free_gb_min": 3.0,
            "urgent_commit_max": 0.93,
            "urgent_free_gb_min": 1.2,
            "router_max_wakes_per_hr": 8,
            "worker_max_wakes_per_hr": 4,
            "recent_owner_chat_min": 15,
            "coalesce_normal_sec": 60,
            "reservation_ttl_min": 3,
            "claim_lease_min": 10,
            "max_wake_attempts": 3,
            "aging_promote_min": 120,
            "overdue_settle_min": 720,
            "auto_compact_window": 250000,
        },
        "bots": {
            router_slug: {
                "slug": router_slug,
                "name": router_name,
                "project_title": f"{router_name} (Router)",
                "role": (
                    f"Chief-of-Staff router for {owner_name}'s T3 Code bots: relays urgent items and decisions, "
                    "compiles digests, renders the dashboard, keeps desk files current, and settles quiet worker threads."
                ),
                "blueprint": "router",
                "thread_id": "",
                "project_id": "",
                "model": "",
                "status": "active",
                "shadow": False,
                "fresh_session": False,
                "deny": [],
                "tasks": ["W-WAKE"],
                "mcp": {},
            }
        },
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k != "bots":
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def config_path(root: Path | str) -> Path:
    return Path(root) / CONFIG_FILENAME


def load_config(root: Path | str) -> dict[str, Any]:
    """Load `<root>/config.json` merged over defaults (returns defaults if missing)."""
    r = Path(root)
    p = config_path(r)
    base = default_config()
    if not p.is_file():
        return base
    raw = json.loads(read_text(p))
    if not isinstance(raw, dict):
        raise ValueError(f"{p} must contain a JSON object")
    merged = _deep_merge(base, raw)
    # Ensure router exists in bots map
    rslug = merged["router"]["slug"]
    if rslug not in (merged.get("bots") or {}):
        merged.setdefault("bots", {})[rslug] = copy.deepcopy(base["bots"]["router"])
        merged["bots"][rslug]["slug"] = rslug
        merged["bots"][rslug]["name"] = merged["router"]["name"]
    return merged


def save_config(root: Path | str, cfg: dict[str, Any]) -> Path:
    p = config_path(root)
    write_atomic(p, json.dumps(cfg, indent=2, ensure_ascii=False) + "\n")
    return p


def router_slug(cfg: dict[str, Any]) -> str:
    return str((cfg.get("router") or {}).get("slug") or "router").lower()


def router_name(cfg: dict[str, Any]) -> str:
    return str((cfg.get("router") or {}).get("name") or "t3po")


def router_state_dir(root: Path | str, cfg: dict[str, Any] | None = None) -> Path:
    c = cfg if cfg is not None else load_config(root)
    return Path(root) / router_slug(c) / "state"


def secrets_dir_for(cfg: dict[str, Any] | None = None) -> Path:
    env = os.environ.get("T3PO_SECRETS_DIR")
    if env:
        return Path(env).expanduser()
    if cfg and cfg.get("secrets_dir"):
        return Path(str(cfg["secrets_dir"])).expanduser()
    return default_secrets_dir()


def is_t3po_workspace(root: Path | str) -> bool:
    """Return True if `<root>/config.json` is an actual t3po workspace config (not an unrelated app config.json)."""
    r = Path(root)
    p = config_path(r)
    if not p.is_file():
        return False
    if (r / "bin" / "t3po.py").is_file():
        return True
    try:
        raw = json.loads(read_text(p))
    except (OSError, ValueError):
        return False
    return isinstance(raw, dict) and isinstance(raw.get("router"), dict) and isinstance(raw.get("bots"), dict)


def find_workspace_root(explicit: str | Path | None = None, cwd: Path | None = None) -> Path:
    """Resolve workspace root: --root > T3PO_ROOT env > nearest ancestor t3po workspace > default."""
    if explicit:
        return Path(explicit).expanduser().resolve()
    env = os.environ.get("T3PO_ROOT")
    if env:
        return Path(env).expanduser().resolve()
    cur = (cwd or Path.cwd()).resolve()
    for cand in (cur, *cur.parents):
        if is_t3po_workspace(cand):
            return cand
    return default_workspace_root()
