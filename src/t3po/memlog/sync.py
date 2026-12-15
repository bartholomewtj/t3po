"""Incremental bus/probe/notes staging, atomic commit, and bot sync orchestration."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
from pathlib import Path
from typing import Any

from .. import t3db
from ..config import load_config, now_local, resolve_t3_db_path
from ..config import router_slug as cfg_router_slug
from ..core import _SEP_CELL_RE, BOT_SLUG_RE, NON_BOT_DIRS, open_sqlite_ro, read_text
from .store import (
    _DATE_PARENS_RE,
    _SHORT_DATE_PARENS_RE,
    _YM_RE,
    MAX_VERBATIM_CHARS,
    MemlogError,
    _clip_line,
    _known_bots,
    _resolve_yearless_date,
    _table_exists,
    clip_body,
    connect_events,
    events_db_path,
    normalize_iso_utc,
    resolve_bot_thread_map,
)
from .t3_ingest import _stage_t3_history

_MONTH_MAP = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def _load_sync_meta(conn: sqlite3.Connection) -> dict[str, str]:
    return {row["key"]: row["value"] for row in conn.execute("SELECT key, value FROM sync_meta")}


def _file_sig(p: Path) -> str:
    try:
        st = p.stat()
        return f"{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return ""


def _bus_row_to_event(
    d: dict[str, Any],
    *,
    target: str,
    is_router: bool,
    archived: bool = False,
) -> tuple[Any, ...]:
    fb = str(d.get("from_bot") or "").lower()
    tb = str(d.get("to_bot") or "").lower()
    kind = str(d.get("kind") or "fyi")
    prio = str(d.get("priority") or "normal")
    title = _clip_line(
        f"[{fb} -> {tb} | {kind}/{prio}] {d.get('subject') or d['id']}",
        180,
    )
    parts: list[str] = []
    if d.get("headline"):
        parts.append(f"Headline: {d['headline']}")
    if d.get("owner_approval"):
        parts.append(f"Approval: {d['owner_approval']}")
    if d.get("body"):
        parts.append(str(d["body"]))
    if d.get("ack_reason"):
        parts.append(f"Ack reason: {d['ack_reason']}")
    meta_obj: dict[str, Any] = {
        "id": d["id"],
        "from": fb,
        "to": tb,
        "wake_class": d.get("wake_class"),
        "status": d.get("status"),
        "revision": d.get("revision"),
        "reply_to": d.get("reply_to"),
        "needs_owner": bool(d.get("needs_owner")),
        "owner_view": bool(d.get("owner_view")),
        "digest_slot": d.get("digest_slot"),
    }
    if archived:
        meta_obj["archived"] = True
    return (
        f"bus:{d['id']}",
        target if not is_router else tb,
        "bus",
        f"bus_{kind}",
        normalize_iso_utc(d.get("created_at")),
        None,
        None,
        fb,
        title,
        clip_body("\n".join(parts), MAX_VERBATIM_CHARS),
        json.dumps(meta_obj, ensure_ascii=False, sort_keys=True),
    )


def _stage_bus_and_probes(
    root: Path,
    target_bot: str,
    rslug: str,
    meta: dict[str, str],
) -> tuple[list[tuple[Any, ...]], dict[str, str]]:
    staged: list[tuple[Any, ...]] = []
    new_meta: dict[str, str] = {}
    target = target_bot.lower()
    is_router = target == rslug

    bus_db = root / "shared" / "bus.sqlite"
    if bus_db.is_file():
        wal = Path(str(bus_db) + "-wal")
        bus_sig = f"{_file_sig(bus_db)}|{_file_sig(wal)}"
        if meta.get("bus_db_sig") != bus_sig:
            bconn = open_sqlite_ro(bus_db, timeout=5.0, allow_query_only_rw=True)
            if bconn is not None:
                try:
                    new_meta["bus_db_sig"] = bus_sig
                    if _table_exists(bconn, "messages"):
                        if is_router:
                            mrows = bconn.execute("SELECT * FROM messages ORDER BY created_at ASC").fetchall()
                        else:
                            mrows = bconn.execute(
                                "SELECT * FROM messages WHERE LOWER(from_bot) = ? OR LOWER(to_bot) = ? ORDER BY created_at ASC",
                                (target, target),
                            ).fetchall()
                        for r in mrows:
                            staged.append(
                                _bus_row_to_event(dict(r), target=target, is_router=is_router, archived=False)
                            )

                    if _table_exists(bconn, "probe_runs"):
                        last_pr_id = int(meta.get("probe_run_last_id") or 0)
                        if is_router:
                            prows = bconn.execute(
                                "SELECT * FROM probe_runs WHERE id > ? ORDER BY id ASC", (last_pr_id,)
                            ).fetchall()
                        else:
                            prows = bconn.execute(
                                "SELECT * FROM probe_runs WHERE id > ? AND LOWER(bot) = ? ORDER BY id ASC",
                                (last_pr_id, target),
                            ).fetchall()
                        max_pr_id = last_pr_id
                        for r in prows:
                            d = dict(r)
                            if int(d["id"]) > max_pr_id:
                                max_pr_id = int(d["id"])
                            title = _clip_line(f"probe:{d['probe_id']} [{d['status']}] {d['summary']}", 160)
                            body = f"Summary: {d['summary']}\nMetrics: {d.get('metrics_json') or '{}'}"
                            staged.append(
                                (
                                    f"probe_run:{d['id']}",
                                    str(d["bot"]).lower(),
                                    "probe_run",
                                    f"probe_{d['probe_id']}",
                                    normalize_iso_utc(d["ran_at"]),
                                    None,
                                    None,
                                    f"probe:{d['probe_id']}",
                                    title,
                                    clip_body(body, MAX_VERBATIM_CHARS),
                                    json.dumps(
                                        {
                                            "probe_id": d["probe_id"],
                                            "status": d["status"],
                                            "alert_emitted": bool(d.get("alert_emitted")),
                                            "alert_msg_id": d.get("alert_msg_id"),
                                        },
                                        ensure_ascii=False,
                                        sort_keys=True,
                                    ),
                                )
                            )
                        if max_pr_id > last_pr_id:
                            new_meta["probe_run_last_id"] = str(max_pr_id)
                finally:
                    bconn.close()

    arch_bus = root / "_archive" / "bus"
    if arch_bus.is_dir():
        for fp in sorted(arch_bus.glob("*.jsonl")):
            rel = fp.relative_to(root).as_posix()
            sig = _file_sig(fp)
            if meta.get(f"fsig:{rel}") == sig:
                continue
            new_meta[f"fsig:{rel}"] = sig
            for line in read_text(fp).splitlines():
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(d, dict) or not d.get("id"):
                    continue
                fb = str(d.get("from_bot") or "").lower()
                tb = str(d.get("to_bot") or "").lower()
                if not is_router and fb != target and tb != target:
                    continue
                staged.append(_bus_row_to_event(d, target=target, is_router=is_router, archived=True))

    return staged, new_meta


def _parse_decision_when(when: str, ref_dt: dt.datetime) -> str:
    s = (when or "").strip()
    tz = ref_dt.tzinfo or dt.timezone.utc
    m_iso = re.search(r"(\d{4}-\d{2}-\d{2})(?:[ T](\d{2}:\d{2}))?", s)
    if m_iso:
        tm = m_iso.group(2) or "00:00"
        return normalize_iso_utc(f"{m_iso.group(1)}T{tm}:00", tz=tz)
    m_dmy = re.search(r"(\d{1,2})\s+([A-Za-z]{3})\s*(?:~?(\d{1,2}):(\d{2}))?", s)
    if m_dmy:
        day = int(m_dmy.group(1))
        mon = _MONTH_MAP.get(m_dmy.group(2).lower())
        if mon:
            hh = int(m_dmy.group(3) or 0)
            mm = int(m_dmy.group(4) or 0)
            return _resolve_yearless_date(mon, day, hh, mm, ref_dt)
    return ""


def _stage_notes_and_decisions(
    root: Path,
    cfg: dict[str, Any],
    target_bot: str,
    meta: dict[str, str],
    ref_dt: dt.datetime,
) -> tuple[list[tuple[Any, ...]], dict[str, str]]:
    staged: list[tuple[Any, ...]] = []
    new_meta: dict[str, str] = {}
    rslug = cfg_router_slug(cfg)
    tz = ref_dt.tzinfo or dt.timezone.utc
    target = target_bot.lower()
    is_router = target == rslug

    arch_files: list[tuple[str, Path]] = []
    if is_router:
        for slug in sorted(_known_bots(root, cfg)):
            st = root / slug / "state"
            if st.is_dir():
                for p in sorted(st.glob("memory-*.md")):
                    arch_files.append((slug, p))
    else:
        st = root / target / "state"
        if st.is_dir():
            for p in sorted(st.glob("memory-*.md")):
                arch_files.append((target, p))

    for owner_bot, fp in arch_files:
        rel = fp.relative_to(root).as_posix()
        sig = _file_sig(fp)
        if meta.get(f"fsig:{rel}") == sig:
            continue
        new_meta[f"fsig:{rel}"] = sig
        for line in read_text(fp).splitlines():
            s = line.strip()
            if not s or s.startswith("#") or (s.startswith("_") and s.endswith("_")):
                continue
            m_full = _DATE_PARENS_RE.search(s)
            if m_full:
                tm = m_full.group(2) or "00:00"
                occ = normalize_iso_utc(f"{m_full.group(1)}T{tm}:00", tz=tz)
            else:
                m_sh = _SHORT_DATE_PARENS_RE.search(s)
                occ = _resolve_yearless_date(int(m_sh.group(1)), int(m_sh.group(2)), 0, 0, ref_dt) if m_sh else ""
            digest = hashlib.sha1(s.encode("utf-8")).hexdigest()[:16]
            staged.append(
                (
                    f"archive:{rel}:{digest}",
                    owner_bot,
                    "archive_note",
                    "memory_archive",
                    occ,
                    None,
                    None,
                    owner_bot,
                    _clip_line(s.lstrip("- "), 150),
                    clip_body(s, MAX_VERBATIM_CHARS),
                    json.dumps({"file": rel}, ensure_ascii=False, sort_keys=True),
                )
            )

    if is_router:
        dlog = root / "shared" / "decisions-log.md"
        if dlog.is_file():
            rel = dlog.relative_to(root).as_posix()
            sig = _file_sig(dlog)
            if meta.get(f"fsig:{rel}") != sig:
                new_meta[f"fsig:{rel}"] = sig
                for line in read_text(dlog).splitlines():
                    if not line.startswith("| "):
                        continue
                    cells = [c.strip() for c in line.strip().strip("|").split("|")]
                    if len(cells) < 3:
                        continue
                    if all(not c or _SEP_CELL_RE.match(c) for c in cells):
                        continue
                    if cells[0].lower() == "decision" and cells[1].lower() == "answer":
                        continue
                    dec, ans, when = cells[0], cells[1], cells[2]
                    digest = hashlib.sha1(f"{dec}|{ans}|{when}".encode()).hexdigest()[:16]
                    staged.append(
                        (
                            f"decision:{digest}",
                            rslug,
                            "decision",
                            "resolved_decision",
                            _parse_decision_when(when, ref_dt),
                            None,
                            None,
                            "owner",
                            _clip_line(f"{dec} -> {ans}", 180),
                            clip_body(f"Decision: {dec}\nAnswer: {ans}\nWhen: {when}", MAX_VERBATIM_CHARS),
                            json.dumps({"when": when}, ensure_ascii=False, sort_keys=True),
                        )
                    )

        log_dir = root / "shared" / "log"
        if log_dir.is_dir():
            for fp in sorted(log_dir.glob("*.md")):
                rel = fp.relative_to(root).as_posix()
                sig = _file_sig(fp)
                if meta.get(f"fsig:{rel}") == sig:
                    continue
                new_meta[f"fsig:{rel}"] = sig
                ym = fp.stem
                ym_fallback = f"{ym}-01T00:00:00.000Z" if _YM_RE.fullmatch(ym) else ""
                for line in read_text(fp).splitlines():
                    s = line.strip()
                    if not s.startswith("- "):
                        continue
                    digest = hashlib.sha1(f"{ym}|{s}".encode()).hexdigest()[:16]
                    m_ts = re.search(r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z?)", s)
                    occ = normalize_iso_utc(m_ts.group(1), tz=tz) if m_ts else ym_fallback
                    staged.append(
                        (
                            f"digest_log:{ym}:{digest}",
                            rslug,
                            "digest_log",
                            "digest_entry",
                            occ,
                            None,
                            None,
                            rslug,
                            _clip_line(s[2:], 160),
                            clip_body(s[2:], MAX_VERBATIM_CHARS),
                            json.dumps({"month": ym}, ensure_ascii=False, sort_keys=True),
                        )
                    )

    return staged, new_meta


def _commit_staged(
    ev_conn: sqlite3.Connection,
    staged_events: list[tuple[Any, ...]],
    staged_runs: list[tuple[Any, ...]],
    meta_updates: dict[str, str],
    bot_slug: str,
    ts: str,
) -> dict[str, int]:
    counts = {
        "runs": 0,
        "messages": 0,
        "tools": 0,
        "requests": 0,
        "bus": 0,
        "probes": 0,
        "archives": 0,
        "decisions": 0,
    }
    src_bucket = {
        "t3_message": "messages",
        "t3_tool": "tools",
        "t3_request": "requests",
        "bus": "bus",
        "probe_run": "probes",
        "archive_note": "archives",
        "decision": "decisions",
        "digest_log": "decisions",
    }

    ev_by_key = {row[0]: row for row in staged_events}
    run_by_id = {row[0]: row for row in staged_runs}

    to_insert_ev: list[tuple[Any, ...]] = []
    to_update_ev: list[tuple[Any, ...]] = []
    if ev_by_key:
        keys = list(ev_by_key.keys())
        existing_ev: dict[str, tuple[Any, ...]] = {}
        for i in range(0, len(keys), 500):
            chunk = keys[i : i + 500]
            ph = ",".join("?" * len(chunk))
            for r in ev_conn.execute(
                f"SELECT event_key, occurred_at, title, body, meta_json FROM events WHERE event_key IN ({ph})",
                chunk,
            ):
                existing_ev[r["event_key"]] = (r["occurred_at"], r["title"], r["body"], r["meta_json"])
        for k, row in ev_by_key.items():
            prev = existing_ev.get(k)
            if prev is None:
                to_insert_ev.append(row)
            elif prev != (row[4], row[8], row[9], row[10]):
                if '"origin": "runtime_request"' in row[10] and '"origin": "turn_item"' in prev[3]:
                    continue
                to_update_ev.append(row)

    to_upsert_runs: list[tuple[Any, ...]] = []
    if run_by_id:
        rids = list(run_by_id.keys())
        existing_runs: dict[str, tuple[Any, ...]] = {}
        for i in range(0, len(rids), 500):
            chunk = rids[i : i + 500]
            ph = ",".join("?" * len(chunk))
            for r in ev_conn.execute(
                f"SELECT run_id, status, completed_at, trigger, summary FROM runs WHERE run_id IN ({ph})",
                chunk,
            ):
                existing_runs[r["run_id"]] = (r["status"], r["completed_at"], r["trigger"], r["summary"])
        for rid, row in run_by_id.items():
            prev = existing_runs.get(rid)
            if prev is None:
                to_upsert_runs.append(row)
                continue
            eff_trig = row[8] if row[8] != "unknown" else prev[2]
            new_sum_bare = (not row[9]) or (row[9] == str(row[4] or ""))
            prev_sum_rich = bool(prev[3]) and (prev[3] != str(prev[0] or ""))
            eff_sum = prev[3] if (new_sum_bare and prev_sum_rich) else row[9]
            if prev != (row[4], row[7], eff_trig, eff_sum):
                to_upsert_runs.append((*row[:8], eff_trig, eff_sum))

    if not to_insert_ev and not to_update_ev and not to_upsert_runs and not meta_updates:
        return counts

    ev_conn.execute("BEGIN IMMEDIATE")
    try:
        if to_insert_ev:
            ev_conn.executemany(
                """INSERT OR IGNORE INTO events (
                       event_key, bot, source, event_type, occurred_at,
                       thread_id, run_id, actor, title, body, meta_json
                   ) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                to_insert_ev,
            )
            for row in to_insert_ev:
                b = src_bucket.get(row[2])
                if b:
                    counts[b] += 1
        if to_update_ev:
            ev_conn.executemany(
                """UPDATE events
                   SET bot = ?, source = ?, event_type = ?, occurred_at = ?,
                       thread_id = ?, run_id = ?, actor = ?, title = ?, body = ?, meta_json = ?
                   WHERE event_key = ?""",
                [(r[1], r[2], r[3], r[4], r[5], r[6], r[7], r[8], r[9], r[10], r[0]) for r in to_update_ev],
            )
            for row in to_update_ev:
                b = src_bucket.get(row[2])
                if b:
                    counts[b] += 1
        if to_upsert_runs:
            ev_conn.executemany(
                """INSERT INTO runs (run_id, bot, thread_id, ordinal, status, provider, started_at, completed_at, trigger, summary)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(run_id) DO UPDATE SET
                       status = excluded.status,
                       completed_at = excluded.completed_at,
                       trigger = CASE WHEN excluded.trigger != 'unknown' THEN excluded.trigger ELSE runs.trigger END,
                       summary = CASE
                           WHEN excluded.summary != '' AND excluded.summary != COALESCE(excluded.status, '') THEN excluded.summary
                           WHEN runs.summary != '' AND runs.summary != COALESCE(runs.status, '') THEN runs.summary
                           ELSE excluded.summary
                       END""",
                to_upsert_runs,
            )
            counts["runs"] += len(to_upsert_runs)
        all_meta = {**meta_updates, "last_sync_at": ts, "bot": bot_slug}
        ev_conn.executemany(
            "INSERT INTO sync_meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            list(all_meta.items()),
        )
        ev_conn.execute("COMMIT")
    except BaseException:
        try:
            ev_conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return counts


def sync_bot(
    root: Path | str,
    bot_slug: str,
    *,
    t3_db: Path | None = None,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    slug = (bot_slug or "").strip().lower()
    if not BOT_SLUG_RE.match(slug) or slug in NON_BOT_DIRS:
        raise MemlogError(f"invalid bot slug {bot_slug!r}")
    if not (r / slug).is_dir():
        raise MemlogError(f"bot folder does not exist: {r / slug}")

    ref_dt = now if now is not None else now_local(cfg)
    dbp = events_db_path(r, slug)
    ev_conn = connect_events(dbp)
    assert ev_conn is not None
    t3_path = Path(t3_db) if t3_db is not None else resolve_t3_db_path(cfg)
    t3_conn = None
    t3_connected = False
    try:
        meta = _load_sync_meta(ev_conn)
        try:
            t3_conn = t3db.open_t3_db(t3_path, cfg=cfg)
            t3_connected = t3_conn is not None
        except sqlite3.Error:
            t3_conn = None
            t3_connected = False

        tid_map = resolve_bot_thread_map(r, cfg, slug)
        t3_ev, t3_runs, t3_meta = _stage_t3_history(t3_conn, tid_map, meta) if t3_conn is not None else ([], [], {})
        bus_ev, bus_meta = _stage_bus_and_probes(r, slug, rslug, meta)
        note_ev, note_meta = _stage_notes_and_decisions(r, cfg, slug, meta, ref_dt)

        merged_meta = {**t3_meta, **bus_meta, **note_meta}
        changed_meta = {k: v for k, v in merged_meta.items() if meta.get(k) != v}
        ts = ref_dt.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        if "last_sync_at" not in meta:
            changed_meta["last_sync_at"] = ts

        written = _commit_staged(ev_conn, t3_ev + bus_ev + note_ev, t3_runs, changed_meta, slug, ts)
        total_events = int(ev_conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        total_runs = int(ev_conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0])
        return {
            "bot": slug,
            "dbPath": str(dbp),
            "t3Connected": t3_connected,
            "threadsScoped": len(tid_map),
            "syncedAt": ts,
            "written": written,
            "totals": {"events": total_events, "runs": total_runs},
        }
    finally:
        if t3_conn is not None:
            t3_conn.close()
        ev_conn.close()


def sync_all(root: Path | str, *, t3_db: Path | None = None, now: dt.datetime | None = None) -> list[dict[str, Any]]:
    r = Path(root)
    cfg = load_config(r)
    out: list[dict[str, Any]] = []
    for slug in sorted(_known_bots(r, cfg)):
        if (r / slug).is_dir():
            out.append(sync_bot(r, slug, t3_db=t3_db, now=now))
    return out
