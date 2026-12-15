"""Event log schema, SQLite connection, redaction/time helpers, and bot/thread scoping."""

from __future__ import annotations

import datetime as dt
import random
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..config import load_config, now_local
from ..config import router_slug as cfg_router_slug
from ..core import (
    BOT_SLUG_RE,
    NON_BOT_DIRS,
    open_sqlite_ro,
    parse_iso,
    parse_registry,
    read_text,
    unfenced_lines,
)

BAD_INPUT = 2
SQL_DENIED = 3

MAX_VERBATIM_CHARS = 32_000
MAX_TOOL_CHARS = 8_000
MAX_QUERY_ROWS = 200
MAX_QUERY_BYTES = 24_000
QUERY_TIMEOUT_S = 2.0
L1_MAX_BYTES = 2048
L1_RUNS_LIMIT = 6
L1_DECISIONS_LIMIT = 5
WATERMARK_OVERLAP_S = 120
ACTIVE_RUN_STATES = ("running", "starting", "queued", "preparing")

_ROTATION_EDGE_RE = re.compile(r"`([^`]+)`\s*(?:→|->)\s*`([^`]+)`")
_DATE_PARENS_RE = re.compile(r"\((\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}))?\)")
_SHORT_DATE_PARENS_RE = re.compile(r"\((\d{2})-(\d{2})\)")
_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_YM_RE = re.compile(r"^\d{4}-\d{2}$")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?<![A-Za-z0-9_-])sk-(?:ant-|or-v1-|proj-)?[A-Za-z0-9_-]{16,}"), "[REDACTED:api-key]"),
    (re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED:gh-token]"),
    (re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{20,}"), "[REDACTED:gh-token]"),
    (re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{30,}"), "[REDACTED:google-key]"),
    (re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{16,}"), "[REDACTED:slack-token]"),
    (re.compile(r"(?<![A-Za-z0-9_-])re_[A-Za-z0-9_]{20,}"), "[REDACTED:resend-key]"),
    (re.compile(r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{16}(?![A-Za-z0-9])"), "[REDACTED:aws-key]"),
    (
        re.compile(
            r"(?i)((?:\\?[\"'])?(?:authorization)(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?(?:bearer|basic)\s+|\bbearer\s+)[A-Za-z0-9._~+/=-]{16,}"
        ),
        r"\1[REDACTED]",
    ),
    (
        re.compile(
            r"(?i)((?:\\?[\"'])?(?:x-auth-key|api[_-]?key|client[_-]?secret|webhook[_-]?secret|access[_-]?token|refresh[_-]?token)(?:\\?[\"'])?\s*[:=]\s*(?:\\?[\"'])?)[A-Za-z0-9._~+/=-]{16,}"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(https?://[^\s'\"<>]+/webhooks?/)[A-Za-z0-9._~+/=-]{16,}[^\s'\"<>]*", re.I), r"\1[REDACTED]"),
]

SCHEMA_BASE_STMTS: tuple[str, ...] = (
    """CREATE TABLE IF NOT EXISTS sync_meta (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS runs (
        run_id        TEXT PRIMARY KEY,
        bot           TEXT NOT NULL,
        thread_id     TEXT NOT NULL,
        ordinal       INTEGER,
        status        TEXT,
        provider      TEXT,
        started_at    TEXT,
        completed_at  TEXT,
        trigger       TEXT NOT NULL DEFAULT 'unknown',
        summary       TEXT NOT NULL DEFAULT ''
    )""",
    "CREATE INDEX IF NOT EXISTS idx_runs_bot_time ON runs (bot, started_at DESC)",
    """CREATE TABLE IF NOT EXISTS events (
        seq           INTEGER PRIMARY KEY AUTOINCREMENT,
        event_key     TEXT NOT NULL UNIQUE,
        bot           TEXT NOT NULL,
        source        TEXT NOT NULL,
        event_type    TEXT NOT NULL,
        occurred_at   TEXT NOT NULL,
        thread_id     TEXT,
        run_id        TEXT,
        actor         TEXT NOT NULL DEFAULT '',
        title         TEXT NOT NULL DEFAULT '',
        body          TEXT NOT NULL DEFAULT '',
        meta_json     TEXT NOT NULL DEFAULT '{}'
    )""",
    "CREATE INDEX IF NOT EXISTS idx_events_time     ON events (occurred_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_source   ON events (source, event_type, occurred_at DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_run      ON events (run_id, seq)",
    "CREATE INDEX IF NOT EXISTS idx_events_bot_time ON events (bot, occurred_at DESC)",
)

SCHEMA_FTS_STMTS: tuple[str, ...] = (
    """CREATE VIRTUAL TABLE IF NOT EXISTS events_fts USING fts5(
        title,
        body,
        actor,
        event_type,
        content='events',
        content_rowid='seq',
        tokenize='porter unicode61'
    )""",
    """CREATE TRIGGER IF NOT EXISTS events_ai AFTER INSERT ON events BEGIN
        INSERT INTO events_fts(rowid, title, body, actor, event_type)
        VALUES (new.seq, new.title, new.body, new.actor, new.event_type);
    END""",
    """CREATE TRIGGER IF NOT EXISTS events_ad AFTER DELETE ON events BEGIN
        INSERT INTO events_fts(events_fts, rowid, title, body, actor, event_type)
        VALUES ('delete', old.seq, old.title, old.body, old.actor, old.event_type);
    END""",
    """CREATE TRIGGER IF NOT EXISTS events_au AFTER UPDATE OF title, body, actor, event_type ON events BEGIN
        INSERT INTO events_fts(events_fts, rowid, title, body, actor, event_type)
        VALUES ('delete', old.seq, old.title, old.body, old.actor, old.event_type);
        INSERT INTO events_fts(rowid, title, body, actor, event_type)
        VALUES (new.seq, new.title, new.body, new.actor, new.event_type);
    END""",
)

EVENTS_SCHEMA_VERSION = 1


class MemlogError(Exception):
    def __init__(self, message: str, exit_code: int = BAD_INPUT):
        super().__init__(message)
        self.exit_code = exit_code


def events_db_path(root: Path | str, bot_slug: str) -> Path:
    return Path(root) / bot_slug / "state" / "events.sqlite"


def redact_secrets(text: str) -> str:
    if not text:
        return ""
    s = str(text)
    for rx, repl in _SECRET_PATTERNS:
        s = rx.sub(repl, s)
    return s


def clip_body(text: str, max_chars: int = MAX_VERBATIM_CHARS) -> str:
    s = redact_secrets(text or "").strip()
    if len(s) <= max_chars:
        return s
    head = int(max_chars * 0.65)
    tail = max_chars - head - 48
    if tail < 200:
        return s[:max_chars] + "\n... [clipped]"
    omitted = len(s) - head - tail
    return s[:head].rstrip() + f"\n... [{omitted} chars omitted] ...\n" + s[-tail:].lstrip()


def _clip_line(s: str, n: int = 120) -> str:
    clean = re.sub(r"\s+", " ", redact_secrets(str(s or ""))).strip()
    return clean if len(clean) <= n else clean[: n - 1] + "…"


def normalize_iso_utc(
    ts: str | None,
    *,
    tz: dt.tzinfo | None = None,
    end_of_day: bool = False,
) -> str:
    if not ts:
        return ""
    raw = str(ts).strip()
    local_tz = tz or dt.timezone.utc
    if _DATE_ONLY_RE.fullmatch(raw):
        parts = [int(x) for x in raw.split("-")]
        try:
            d = (
                dt.datetime(parts[0], parts[1], parts[2], 23, 59, 59, 999000, tzinfo=local_tz)
                if end_of_day
                else dt.datetime(parts[0], parts[1], parts[2], 0, 0, 0, 0, tzinfo=local_tz)
            )
            return d.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        except ValueError:
            return ""
    parsed = parse_iso(raw, default_tz=local_tz)
    if parsed is None:
        return ""
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def fmt_local_short(ts: str | None, cfg: dict[str, Any]) -> str:
    if not ts:
        return "?"
    parsed = parse_iso(ts)
    if parsed is None:
        return str(ts)[:16]
    tz = now_local(cfg).tzinfo
    return parsed.astimezone(tz).strftime("%Y-%m-%d %H:%M")


def _watermark_floor(wm: str, overlap_s: int = WATERMARK_OVERLAP_S) -> str:
    parsed = parse_iso(wm)
    if parsed is None:
        return ""
    floored = parsed.astimezone(dt.timezone.utc) - dt.timedelta(seconds=overlap_s)
    return floored.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _resolve_yearless_date(mon: int, day: int, hh: int, mm: int, ref_dt: dt.datetime) -> str:
    """Resolve a month/day without a year; reject invalid dates and roll future dates back 1 year."""
    yr = ref_dt.year
    tz = ref_dt.tzinfo or dt.timezone.utc
    try:
        cand = dt.datetime(yr, mon, day, hh, mm, tzinfo=tz)
    except ValueError:
        return ""
    if cand > ref_dt + dt.timedelta(days=1):
        try:
            cand = dt.datetime(yr - 1, mon, day, hh, mm, tzinfo=tz)
        except ValueError:
            return ""
    return cand.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _supports_fts5(conn: sqlite3.Connection) -> bool:
    try:
        opts = {r[0].upper() for r in conn.execute("PRAGMA compile_options").fetchall()}
        return any(o == "ENABLE_FTS5" or o.startswith("ENABLE_FTS5=") for o in opts)
    except sqlite3.Error:
        return False


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def connect_events(path: Path, *, readonly: bool = False) -> sqlite3.Connection | None:
    if readonly:
        return open_sqlite_ro(path, timeout=5.0, allow_query_only_rw=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    last_err: Exception | None = None
    for attempt in range(8):
        conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 5000")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
            if int(conn.execute("PRAGMA user_version").fetchone()[0]) < EVENTS_SCHEMA_VERSION:
                conn.execute("BEGIN IMMEDIATE")
                try:
                    if int(conn.execute("PRAGMA user_version").fetchone()[0]) < EVENTS_SCHEMA_VERSION:
                        for stmt in SCHEMA_BASE_STMTS:
                            conn.execute(stmt)
                        if _supports_fts5(conn):
                            for stmt in SCHEMA_FTS_STMTS:
                                conn.execute(stmt)
                        conn.execute(f"PRAGMA user_version = {EVENTS_SCHEMA_VERSION}")
                    conn.execute("COMMIT")
                except BaseException:
                    try:
                        conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    raise
            return conn
        except sqlite3.OperationalError as e:
            conn.close()
            low = str(e).lower()
            if ("locked" in low or "busy" in low) and attempt < 7:
                last_err = e
                time.sleep(0.02 + random.uniform(0.01, 0.06) * (attempt + 1))
                continue
            raise
        except BaseException:
            conn.close()
            raise
    assert last_err is not None
    raise last_err


def _open_events_ro(root: Path, bot_slug: str) -> sqlite3.Connection:
    dbp = events_db_path(root, bot_slug)
    if not dbp.is_file():
        launcher = root / "bin" / "t3po.py"
        hint = (
            f'python -I "{launcher}" log sync --bot {bot_slug}'
            if launcher.is_file()
            else f"t3po log sync --bot {bot_slug}"
        )
        raise MemlogError(f"no event log yet for bot {bot_slug!r} ({dbp}); run `{hint}` first")
    conn = connect_events(dbp, readonly=True)
    if conn is None:
        raise MemlogError(f"could not open event log for {bot_slug!r}")
    return conn


# ---------- identity & scoping ----------


def _known_bots(root: Path, cfg: dict[str, Any]) -> set[str]:
    rslug = cfg_router_slug(cfg)
    known = {rslug}
    for slug in cfg.get("bots") or {}:
        known.add(str(slug).lower())
    for row in parse_registry(root / "registry.md"):
        if row.get("folder"):
            known.add(row["folder"].lower())
    return known


def detect_cwd_bot(root: Path, cfg: dict[str, Any], cwd: Path | None = None) -> str | None:
    r = root.resolve()
    c = (cwd or Path.cwd()).resolve()
    try:
        rel = c.relative_to(r)
    except ValueError:
        return None
    if not rel.parts:
        return None
    top = rel.parts[0].lower()
    if top in NON_BOT_DIRS:
        return None
    if top in _known_bots(root, cfg):
        return top
    return None


def resolve_and_verify_bot(
    root: Path | str,
    bot_arg: str | None,
    *,
    cwd: Path | None = None,
) -> str:
    """Resolve target bot slug and enforce worker CWD isolation."""
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    cwd_bot = detect_cwd_bot(r, cfg, cwd=cwd)
    slug = (bot_arg or cwd_bot or "").strip().lower()
    if not slug:
        raise MemlogError("--bot <slug> is required when running outside a bot folder")
    if not BOT_SLUG_RE.match(slug) or slug in NON_BOT_DIRS:
        raise MemlogError(f"invalid bot slug {bot_arg!r}")
    if cwd_bot is not None and cwd_bot != rslug and cwd_bot != slug:
        raise MemlogError(
            f"bot {slug!r} does not match your hard-bound bot folder {cwd_bot!r}; access denied",
            BAD_INPUT,
        )
    known = _known_bots(r, cfg)
    if known and slug not in known:
        raise MemlogError(f"unknown or retired bot {slug!r}")
    return slug


def _parse_rotation_lineage(root: Path, rslug: str) -> dict[str, list[str]]:
    edges: dict[str, list[str]] = {}
    rot = root / rslug / "state" / "rotation.md"
    if not rot.is_file():
        return edges
    in_history = False
    for line in unfenced_lines(read_text(rot)):
        if line.startswith("## "):
            in_history = line[3:].strip().lower() == "history"
            continue
        if not in_history:
            continue
        m = _ROTATION_EDGE_RE.search(line)
        if m:
            old_id, new_id = m.group(1).strip(), m.group(2).strip()
            if old_id and new_id and old_id != new_id:
                edges.setdefault(new_id, []).append(old_id)
    return edges


def _config_previous_thread_ids(cfg: dict[str, Any], slug: str) -> list[str]:
    spec = (cfg.get("bots") or {}).get(slug)
    if isinstance(spec, dict):
        prev = spec.get("previous_thread_ids") or []
        if isinstance(prev, list):
            return [str(x).strip() for x in prev if isinstance(x, str) and x.strip()]
    return []


def resolve_bot_thread_map(root: Path, cfg: dict[str, Any], target_bot: str) -> dict[str, str]:
    """Return `{thread_id: owning_bot_slug}` strictly scoped to `target_bot` (or fleet for router).

    Reads ONLY owner/router-owned `registry.md`, `config.json`, and `<router>/state/rotation.md`
    (never worker-writable files and never thread-title matching). Rejects any thread ID belonging
    to another registered bot when scoping a worker.
    """
    rslug = cfg_router_slug(cfg)
    reg = parse_registry(root / "registry.md")
    edges = _parse_rotation_lineage(root, rslug)
    target = target_bot.lower()

    bot_tids: dict[str, list[str]] = {}
    for row in reg:
        s = row["folder"].lower()
        if row.get("threadId"):
            bot_tids.setdefault(s, []).append(row["threadId"])
    for slug, spec in (cfg.get("bots") or {}).items():
        if isinstance(spec, dict) and spec.get("thread_id"):
            bot_tids.setdefault(slug.lower(), []).append(str(spec["thread_id"]))

    def expand(slug: str) -> list[str]:
        seeds = list(bot_tids.get(slug, [])) + _config_previous_thread_ids(cfg, slug)
        seen: list[str] = []
        visited: set[str] = set()
        stack = list(seeds)
        while stack:
            tid = stack.pop()
            if not tid or tid in visited:
                continue
            visited.add(tid)
            seen.append(tid)
            for parent in edges.get(tid, []):
                if parent not in visited:
                    stack.append(parent)
        return seen

    all_bot_tids: dict[str, list[str]] = {slug: expand(slug) for slug in sorted(_known_bots(root, cfg))}

    tid_map: dict[str, str] = {}
    if target == rslug:
        for slug, tids in all_bot_tids.items():
            for tid in tids:
                tid_map[tid] = slug
    else:
        other_tids: set[str] = set()
        for slug, tids in all_bot_tids.items():
            if slug != target:
                other_tids.update(tids)
        for tid in all_bot_tids.get(target, []):
            if tid not in other_tids:
                tid_map[tid] = target
    return tid_map
