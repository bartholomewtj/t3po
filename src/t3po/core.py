"""Core stdlib utilities for t3po: atomic I/O, fence-safe markdown, read-only SQLite, and registry helpers."""
from __future__ import annotations

import datetime as dt
import os
import re
import sqlite3
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any

TRUE_WORDS = {"yes", "true", "y", "1", "on"}
NON_BOT_DIRS = {"bin", "shared", "_archive", "__pycache__", ".claude", ".git", "tools"}

SLUG_SANITIZE_RE = re.compile(r"[^a-z0-9-]+")
BOT_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
FROM_RE = re.compile(r"^(?:probe:[a-z0-9][a-z0-9_-]{0,47}|[a-z0-9][a-z0-9_-]{0,47})$")
RECIPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,159}$")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_RETIRED_RE = re.compile(r"^\s*(removed|retired)\b", re.I)
_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")
_FRAC_SEC_RE = re.compile(r"\.(\d+)(?=(?:[+-]\d{2}:\d{2}|Z)?$)")


# ---------- stdio ----------

def ensure_utf8_stdio() -> None:
    """Prevent UnicodeEncodeError/UnicodeDecodeError on Windows cp1252 consoles (incl. `python -I`)."""
    if sys.stdin is not None and hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8-sig", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:  # noqa: BLE001
                pass


# ---------- file I/O ----------

def read_text(path: Path | str) -> str:
    """Read UTF-8 text with or without BOM, tolerant of mixed newlines."""
    return Path(path).read_text(encoding="utf-8-sig", errors="replace")


def write_atomic(path: Path | str, text: str, encoding: str = "utf-8") -> None:
    """Write via a unique temp file in the target folder, fsync, then os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix="." + target.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        for attempt in range(5):
            try:
                os.replace(tmp, target)
                break
            except PermissionError:
                if attempt == 4:
                    raise
                time.sleep(0.1 * (attempt + 1))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ---------- strings & markdown ----------

def unquote(value: Any) -> str:
    v = str(value if value is not None else "").strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1].strip()
    return v.strip('"').strip()


def flag(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    v = unquote(value).lower()
    if not v:
        return default
    return v in TRUE_WORDS


def bad_header_value(value: Any) -> bool:
    return value is not None and ("\r" in str(value) or "\n" in str(value))


def sanitize_slug(raw: str, max_len: int = 40) -> str:
    cleaned = SLUG_SANITIZE_RE.sub("-", (raw or "").strip().lower()).strip("-")
    cleaned = re.sub(r"-{2,}", "-", cleaned)
    return (cleaned[:max_len].strip("-")) or "msg"


def fill_placeholders(template: str, mapping: dict[str, str]) -> str:
    """Single-pass longest-first placeholder replacement (no double expansion)."""
    if not mapping:
        return template
    rx = re.compile("|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)))
    return rx.sub(lambda m: mapping[m.group(0)], template)


def md_parts(text: str):
    """Yield ('text', line) or ('fence', opener, body_lines, closed) for fenced markdown."""
    fence = None
    opener = ""
    body: list[str] = []
    for line in text.splitlines():
        m = _FENCE_RE.match(line)
        if fence is None:
            if m:
                fence, opener, body = m.group(1), line, []
                continue
            yield ("text", line)
        elif (
            m
            and m.group(1)[0] == fence[0]
            and len(m.group(1)) >= len(fence)
            and not line.strip()[len(m.group(1)) :].strip()
        ):
            yield ("fence", opener, body, True)
            fence = None
        else:
            body.append(line)
    if fence is not None:
        yield ("fence", opener, body, False)


def unfenced_lines(text: str):
    for part in md_parts(text):
        if part[0] == "text":
            yield part[1]


def sections(md: str) -> dict[str, list[str]]:
    """Map `## Heading` -> its `- ` bullet items (skipping fenced code blocks)."""
    out: dict[str, list[str]] = {}
    cur: str | None = None
    for line in unfenced_lines(md):
        if line.startswith("## "):
            cur = line[3:].strip()
            out[cur] = []
        elif cur is not None and line.startswith("- "):
            out[cur].append(line[2:].strip())
    return out


# ---------- timestamps ----------

def fmt_iso(t: dt.datetime) -> str:
    """ISO-8601 seconds-precision timestamp preserving timezone offset."""
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.isoformat(timespec="seconds")


def fmt_utc(t: dt.datetime) -> str:
    """Canonical UTC ISO-8601 (`YYYY-MM-DDTHH:MM:SSZ`) for lexicographically safe SQLite storage/queries."""
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)
    return t.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def normalize_hhmm(raw: str, *, field_name: str = "time") -> str:
    """Validate and zero-pad an `H:MM` / `HH:MM` time string to `HH:MM`."""
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(raw or ""))
    if not m:
        raise ValueError(f"invalid {field_name} {raw!r}; expected HH:MM (24-hour)")
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ValueError(f"out-of-range {field_name} {raw!r}; expected 00:00..23:59")
    return f"{hh:02d}:{mm:02d}"


def parse_iso(ts: str | None, default_tz: dt.tzinfo | None = None) -> dt.datetime | None:
    if not ts:
        return None
    raw = str(ts).strip()
    if not raw:
        return None
    # Python 3.10 rejects fractional seconds other than 3 or 6 digits (e.g., Windows .ToString('o') 7-digit ticks).
    norm = _FRAC_SEC_RE.sub(lambda m: "." + m.group(1)[:6].ljust(6, "0"), raw)
    if norm.endswith(("Z", "z")):
        norm = norm[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(norm)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=default_tz or dt.timezone.utc)
    return parsed


def parse_iso_utc(ts: str | None) -> dt.datetime | None:
    parsed = parse_iso(ts, default_tz=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc) if parsed is not None else None


# ---------- SQLite ----------

def open_sqlite_ro(
    path: Path | str,
    timeout: float = 5.0,
    *,
    allow_query_only_rw: bool = False,
) -> sqlite3.Connection | None:
    """Open an existing SQLite DB strictly read-only with URI-escaped path and NO `immutable=1`.

    When `allow_query_only_rw=True` (used for `bus.sqlite`), tries `mode=rw` + `PRAGMA query_only=ON`
    so SQLite coordinates cleanly with concurrent WAL writers and cleans up `-wal`/`-shm` on close,
    falling back to `mode=ro` if the file is read-only.
    For external DBs (such as T3's `statev2.sqlite`), keep `allow_query_only_rw=False`.
    """
    p = Path(path)
    if not p.is_file():
        return None
    escaped = urllib.parse.quote(p.resolve().as_posix(), safe="/:")
    conn: sqlite3.Connection | None = None
    if allow_query_only_rw:
        try:
            conn = sqlite3.connect(f"file:{escaped}?mode=rw", uri=True, timeout=timeout)
        except sqlite3.OperationalError:
            conn = None
    if conn is None:
        conn = sqlite3.connect(f"file:{escaped}?mode=ro", uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
        conn.execute("PRAGMA query_only = ON")
    except BaseException:
        conn.close()
        raise
    return conn


# ---------- registry.md ----------

def parse_registry(path: Path | str, skip_names: tuple[str, ...] | set[str] = ()) -> list[dict[str, str]]:
    """Parse active rows of registry.md, skipping retired/removed bots."""
    p = Path(path)
    rows: list[dict[str, str]] = []
    try:
        text = read_text(p)
    except OSError:
        return rows
    skip = set(skip_names)
    for line in text.splitlines():
        if not line.startswith("| ") or line.startswith("| Bot ") or line.startswith("|---"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if not cells or all(_SEP_CELL_RE.match(c) for c in cells):
            continue
        if len(cells) < 5 or cells[0] in skip or _RETIRED_RE.match(cells[-1]):
            continue
        m_tid = re.search(r"`([^`]+)`", cells[2])
        tid = m_tid.group(1) if m_tid else cells[2].strip("`")
        if tid in ("pending", "none", "-", "—"):
            tid = ""
        if len(cells) >= 6:
            model = cells[3].strip("`")
            tasks, status = cells[4], cells[5]
        else:
            model = ""
            tasks, status = cells[3], cells[4]
        rows.append(
            {
                "name": cells[0],
                "folder": cells[1].strip("`"),
                "threadId": tid,
                "model": model,
                "tasks": tasks,
                "status": status,
            }
        )
    return rows


def render_registry(cfg: dict[str, Any], updated_date: str) -> str:
    """Render registry.md deterministically from workspace config.json."""
    router = cfg["router"]
    router_slug = router["slug"]
    lines = [
        "# Registry",
        "",
        f"_Generated from `config.json` by `t3po sync` ({updated_date}). Task schedules and IDs live only in each bot's `tasks/` folder; the Model column is informational._",
        "",
        "| Bot | Folder | Thread id | Model | Tasks | Status |",
        "|---|---|---|---|---|---|",
    ]

    def _fmt_row(entry: dict[str, Any], is_router: bool = False) -> str:
        name = entry.get("name") or entry["slug"]
        slug = entry["slug"]
        tid = entry.get("thread_id") or "pending"
        tid_cell = f"`{tid}`" if tid != "pending" else "`pending`"
        model = entry.get("model") or "user-selected"
        tasks = ", ".join(entry.get("tasks") or ["W-WAKE"])
        tasks_cell = f"{tasks} (`{slug}/tasks/`)"
        status_parts = [str(entry.get("status") or "configured")]
        if not is_router and entry.get("shadow"):
            status_parts.append("shadow")
        pid = entry.get("project_id")
        if pid:
            status_parts.append(f"project `{pid}`")
        return f"| {name} | `{slug}` | {tid_cell} | `{model}` | {tasks_cell} | {', '.join(status_parts)} |"

    bots_map: dict[str, dict[str, Any]] = cfg.get("bots") or {}
    router_entry = dict(bots_map.get(router_slug, {}))
    router_entry.setdefault("slug", router_slug)
    router_entry.setdefault("name", router.get("name", "t3po"))
    router_entry.setdefault("thread_id", router.get("thread_id", ""))
    router_entry.setdefault("project_id", router.get("project_id", ""))
    router_entry.setdefault("model", router.get("model", ""))
    router_entry.setdefault("tasks", ["W-WAKE"])
    router_entry.setdefault("status", "active")
    lines.append(_fmt_row(router_entry, is_router=True))

    for slug in sorted(k for k in bots_map if k != router_slug):
        entry = dict(bots_map[slug])
        entry.setdefault("slug", slug)
        lines.append(_fmt_row(entry, is_router=False))

    return "\n".join(lines) + "\n"
