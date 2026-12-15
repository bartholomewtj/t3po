"""Strictly read-only SQLite query engine, FTS5 search, event reader, and describe."""

from __future__ import annotations

import json
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from ..config import load_config, now_local
from .store import (
    BAD_INPUT,
    MAX_QUERY_BYTES,
    MAX_QUERY_ROWS,
    QUERY_TIMEOUT_S,
    SQL_DENIED,
    MemlogError,
    _open_events_ro,
    _table_exists,
    events_db_path,
    normalize_iso_utc,
)

_FTS_TOKEN_RE = re.compile(r"\w+")

_DENIED_SQL_FUNCTIONS = {
    "load_extension",
    "fts5",
    "fts5_source_id",
}


def _ro_authorizer(action: int, arg1: Any, arg2: Any, dbname: Any, source: Any) -> int:
    if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ):
        return sqlite3.SQLITE_OK
    if action == getattr(sqlite3, "SQLITE_RECURSIVE", 33):
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_PRAGMA and str(arg1 or "").lower() == "data_version" and arg2 is None:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION:
        fname = str(arg2 or "").lower()
        if fname in _DENIED_SQL_FUNCTIONS:
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def describe_bot(root: Path | str, bot_slug: str) -> dict[str, Any]:
    r = Path(root)
    conn = _open_events_ro(r, bot_slug)
    try:
        by_source = {
            row["source"]: int(row["n"])
            for row in conn.execute("SELECT source, COUNT(*) AS n FROM events GROUP BY source ORDER BY n DESC")
        }
        by_type = {
            row["event_type"]: int(row["n"])
            for row in conn.execute(
                "SELECT event_type, COUNT(*) AS n FROM events GROUP BY event_type ORDER BY n DESC LIMIT 20"
            )
        }
        span = conn.execute(
            "SELECT MIN(occurred_at) AS lo, MAX(occurred_at) AS hi FROM events WHERE occurred_at != ''"
        ).fetchone()
        total_events = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        total_runs = int(conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        meta = {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM sync_meta")}
        tables = {tbl: [c["name"] for c in conn.execute(f"PRAGMA table_info({tbl})")] for tbl in ("events", "runs")}
        return {
            "bot": bot_slug,
            "dbPath": str(events_db_path(r, bot_slug)),
            "lastSyncAt": meta.get("last_sync_at", ""),
            "totalEvents": total_events,
            "totalRuns": total_runs,
            "dateRange": {"earliest": span["lo"] if span else None, "latest": span["hi"] if span else None},
            "bySource": by_source,
            "byEventType": by_type,
            "fts5Enabled": _table_exists(conn, "events_fts"),
            "tables": tables,
        }
    finally:
        conn.close()


def _safe_fts_query(raw: str) -> str:
    tokens = _FTS_TOKEN_RE.findall(raw or "")
    if not tokens:
        return ""
    return " ".join(f'"{t}"' for t in tokens)


def search_events(
    root: Path | str,
    bot_slug: str,
    query: str,
    *,
    source: str | None = None,
    event_type: str | None = None,
    since: str | None = None,
    until: str | None = None,
    limit: int = 20,
    raw_fts: bool = False,
) -> dict[str, Any]:
    r = Path(root)
    cfg = load_config(r)
    tz = now_local(cfg).tzinfo
    q = (query or "").strip()
    if not q:
        raise MemlogError("search query must not be empty")
    lim = max(1, min(int(limit), MAX_QUERY_ROWS))
    conn = _open_events_ro(r, bot_slug)
    try:
        where_parts: list[str] = []
        params: list[Any] = []
        if source:
            where_parts.append("e.source = ?")
            params.append(source.strip())
        if event_type:
            where_parts.append("e.event_type = ?")
            params.append(event_type.strip())
        if since:
            s_norm = normalize_iso_utc(since, tz=tz, end_of_day=False)
            if not s_norm:
                raise MemlogError(f"invalid --since timestamp: {since!r}")
            where_parts.append("e.occurred_at >= ?")
            params.append(s_norm)
        if until:
            u_norm = normalize_iso_utc(until, tz=tz, end_of_day=True)
            if not u_norm:
                raise MemlogError(f"invalid --until timestamp: {until!r}")
            where_parts.append("e.occurred_at <= ?")
            params.append(u_norm)

        extra_where = (" AND " + " AND ".join(where_parts)) if where_parts else ""
        used_fts = _table_exists(conn, "events_fts")
        effective_q = q
        if used_fts:
            sql_fts = f"""
                SELECT e.seq, e.event_key, e.bot, e.source, e.event_type, e.occurred_at,
                       e.run_id, e.actor, e.title,
                       snippet(events_fts, -1, '[', ']', ' … ', 28) AS snippet,
                       bm25(events_fts) AS rank
                FROM events_fts
                JOIN events e ON e.seq = events_fts.rowid
                WHERE events_fts MATCH ?{extra_where}
                ORDER BY rank ASC, e.occurred_at DESC
                LIMIT ?
            """
            try:
                match_expr = q if raw_fts else _safe_fts_query(q)
                if not match_expr:
                    raise MemlogError("search query contained no searchable tokens")
                effective_q = match_expr
                rows = conn.execute(sql_fts, [match_expr, *params, lim]).fetchall()
            except sqlite3.OperationalError as e:
                if raw_fts:
                    fallback = _safe_fts_query(q)
                    if not fallback:
                        raise MemlogError(f"invalid FTS5 query: {e}", BAD_INPUT) from e
                    effective_q = fallback
                    try:
                        rows = conn.execute(sql_fts, [fallback, *params, lim]).fetchall()
                    except sqlite3.OperationalError as e2:
                        raise MemlogError(f"invalid FTS5 query: {e2}", BAD_INPUT) from e2
                else:
                    raise MemlogError(f"search failed: {e}", BAD_INPUT) from e
        else:
            like = f"%{q}%"
            rows = conn.execute(
                f"""SELECT e.seq, e.event_key, e.bot, e.source, e.event_type, e.occurred_at,
                           e.run_id, e.actor, e.title, substr(e.body, 1, 240) AS snippet, 0.0 AS rank
                    FROM events e
                    WHERE (e.title LIKE ? OR e.body LIKE ?){extra_where}
                    ORDER BY e.occurred_at DESC
                    LIMIT ?""",
                [like, like, *params, lim],
            ).fetchall()
        return {
            "bot": bot_slug,
            "query": q,
            "effectiveQuery": effective_q,
            "fts5": used_fts,
            "untrustedData": True,
            "count": len(rows),
            "hits": [dict(row) for row in rows],
        }
    finally:
        conn.close()


def read_events(
    root: Path | str,
    bot_slug: str,
    *,
    run_id: str | None = None,
    seq: int | None = None,
    window: int = 5,
    recent: int | None = None,
    source: str | None = None,
) -> dict[str, Any]:
    r = Path(root)
    conn = _open_events_ro(r, bot_slug)
    try:
        params: list[Any] = []
        src_clause = ""
        if source:
            src_clause = " AND source = ?"
            params.append(source.strip())

        if run_id:
            rows = conn.execute(
                f"""SELECT seq, event_key, bot, source, event_type, occurred_at, thread_id, run_id, actor, title, body, meta_json
                    FROM events WHERE run_id = ?{src_clause} ORDER BY seq ASC LIMIT ?""",
                [run_id, *params, MAX_QUERY_ROWS],
            ).fetchall()
            mode = f"run={run_id}"
        elif seq is not None:
            w = max(0, min(int(window), 50))
            lo, hi = int(seq) - w, int(seq) + w
            rows = conn.execute(
                f"""SELECT seq, event_key, bot, source, event_type, occurred_at, thread_id, run_id, actor, title, body, meta_json
                    FROM events WHERE seq BETWEEN ? AND ?{src_clause} ORDER BY seq ASC""",
                [lo, hi, *params],
            ).fetchall()
            mode = f"seq={seq}±{w}"
        else:
            n = max(1, min(int(recent or 15), MAX_QUERY_ROWS))
            where_s = "WHERE source = ?" if source else ""
            rows = conn.execute(
                f"""SELECT seq, event_key, bot, source, event_type, occurred_at, thread_id, run_id, actor, title, body, meta_json
                    FROM events {where_s} ORDER BY occurred_at DESC, seq DESC LIMIT ?""",
                [*params, n],
            ).fetchall()
            rows = list(reversed(rows))
            mode = f"recent={n}"

        return {
            "bot": bot_slug,
            "mode": mode,
            "untrustedData": True,
            "count": len(rows),
            "events": [dict(row) for row in rows],
        }
    finally:
        conn.close()


def _truncate_oversized_row(rec: dict[str, Any], max_bytes: int) -> dict[str, Any]:
    budget = max(128, max_bytes - 64)
    out = dict(rec)
    for k, v in list(out.items()):
        if isinstance(v, str) and len(v.encode("utf-8")) > budget // max(1, len(out)):
            per_col = max(64, budget // max(1, len(out)))
            raw_b = v.encode("utf-8")[:per_col]
            out[k] = raw_b.decode("utf-8", errors="ignore") + "… [truncated]"
    if len(json.dumps(out, ensure_ascii=False, default=str).encode("utf-8")) <= max_bytes:
        return out
    raw_json = json.dumps(rec, ensure_ascii=False, default=str).encode("utf-8")[: max(64, max_bytes - 48)]
    return {"_truncated": raw_json.decode("utf-8", errors="ignore") + "…"}


def query_events(
    root: Path | str,
    bot_slug: str,
    sql: str,
    *,
    limit: int = 50,
    max_bytes: int = MAX_QUERY_BYTES,
    timeout_s: float = QUERY_TIMEOUT_S,
) -> dict[str, Any]:
    r = Path(root)
    raw = (sql or "").strip()
    if not raw:
        raise MemlogError("SQL query must not be empty")
    if raw.endswith(";"):
        raw = raw[:-1].strip()
    if not raw:
        raise MemlogError("SQL query must not be empty")

    stripped_no_comments = re.sub(r"(?s)/\*.*?\*/", " ", raw)
    stripped_no_comments = re.sub(r"(?m)--[^\n]*", " ", stripped_no_comments).strip()
    first_tok = stripped_no_comments.split(None, 1)[0].upper() if stripped_no_comments else ""
    if first_tok not in ("SELECT", "WITH"):
        raise MemlogError(
            f"SQL rejected (only read-only SELECT / WITH queries are allowed; got {first_tok or '?'})",
            SQL_DENIED,
        )

    lim = max(1, min(int(limit), MAX_QUERY_ROWS))
    conn = _open_events_ro(r, bot_slug)
    try:
        # Warm up FTS5 vtable construction BEFORE installing the read-only authorizer:
        # older SQLite builds (e.g. 3.39 in Python 3.10.11 on macOS/Windows) invoke
        # `fts5()` internally during `fts5InitVtab`, while keeping `fts5()` denied to user SQL.
        if _table_exists(conn, "events_fts"):
            try:
                conn.execute("SELECT 1 FROM events_fts LIMIT 0").fetchall()
            except sqlite3.Error:
                pass
        conn.set_authorizer(_ro_authorizer)
        deadline = time.monotonic() + max(0.2, float(timeout_s))

        def _guard() -> int:
            return 1 if time.monotonic() > deadline else 0

        conn.set_progress_handler(_guard, 10_000)
        try:
            cur = conn.execute(raw)
        except (sqlite3.Error, sqlite3.Warning) as e:
            msg = str(e)
            low = msg.lower()
            if any(k in low for k in ("not authorized", "authorization denied", "readonly", "one statement")):
                raise MemlogError(f"SQL rejected (strictly read-only single SELECT allowed): {msg}", SQL_DENIED) from e
            if "interrupted" in low:
                raise MemlogError(f"SQL query exceeded safety timeout ({timeout_s}s)", SQL_DENIED) from e
            raise MemlogError(f"SQL error: {msg}", BAD_INPUT) from e

        cols = [d[0] for d in (cur.description or [])]
        rows_out: list[dict[str, Any]] = []
        truncated = False
        used_bytes = 0
        try:
            while True:
                row = cur.fetchone()
                if row is None:
                    break
                if len(rows_out) >= lim:
                    truncated = True
                    break
                rec = {cols[i]: row[i] for i in range(len(cols))}
                rb = len(json.dumps(rec, ensure_ascii=False, default=str).encode("utf-8"))
                if rb > max_bytes and not rows_out:
                    rows_out.append(_truncate_oversized_row(rec, max_bytes))
                    truncated = True
                    break
                if used_bytes + rb > max_bytes:
                    truncated = True
                    break
                rows_out.append(rec)
                used_bytes += rb
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e).lower():
                raise MemlogError(f"SQL query exceeded safety timeout ({timeout_s}s)", SQL_DENIED) from e
            raise MemlogError(f"SQL error: {e}", BAD_INPUT) from e
        return {
            "bot": bot_slug,
            "columns": cols,
            "count": len(rows_out),
            "truncated": truncated,
            "untrustedData": True,
            "rows": rows_out,
        }
    finally:
        conn.close()
