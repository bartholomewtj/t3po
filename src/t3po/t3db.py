"""Strictly read-only reader for T3 Code's `statev2.sqlite`."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
from pathlib import Path
from typing import Any

from .config import resolve_t3_db_path
from .core import open_sqlite_ro, parse_iso, parse_iso_utc

ACTIVE_RUN_STATES = ("running", "starting", "queued", "preparing")
LAST_MESSAGE_HEAD = 150
LAST_MESSAGE_TAIL = 450


def open_t3_db(db_path: Path | None = None, cfg: dict[str, Any] | None = None) -> sqlite3.Connection | None:
    """Strictly read-only connection to `statev2.sqlite`, or None when absent."""
    p = Path(db_path) if db_path is not None else resolve_t3_db_path(cfg)
    return open_sqlite_ro(p, timeout=5.0, allow_query_only_rw=False)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
    return row is not None


def _latest_run(conn: sqlite3.Connection, thread_id: str) -> dict[str, Any] | None:
    if not _table_exists(conn, "orchestration_v2_projection_runs"):
        return None
    row = conn.execute(
        """SELECT run_id, status, requested_at, completed_at, ordinal
           FROM orchestration_v2_projection_runs
           WHERE thread_id = ?
           ORDER BY ordinal DESC LIMIT 1""",
        (thread_id,),
    ).fetchone()
    return dict(row) if row else None


def query_t3_threads(conn: sqlite3.Connection, thread_ids: list[str]) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    clean_ids = [t for t in thread_ids if t]
    if not clean_ids or not _table_exists(conn, "orchestration_v2_projection_threads"):
        return out
    has_counts = _table_exists(conn, "orchestration_v2_projection_thread_item_counts")
    has_reqs = _table_exists(conn, "orchestration_v2_projection_runtime_requests")
    placeholders = ",".join("?" * len(clean_ids))
    count_expr = (
        "(SELECT c.item_count FROM orchestration_v2_projection_thread_item_counts c WHERE c.thread_id = t.thread_id)"
        if has_counts
        else "NULL"
    )
    sql = f"""
        SELECT t.thread_id, t.project_id, t.title, t.provider_instance_id,
               t.updated_at, t.archived_at, t.deleted_at, t.payload_json,
               {count_expr} AS item_count
        FROM orchestration_v2_projection_threads t
        WHERE t.thread_id IN ({placeholders})
    """
    for row in conn.execute(sql, clean_ids):
        tid = row["thread_id"]
        payload: dict[str, Any] = {}
        try:
            parsed = json.loads(row["payload_json"]) if row["payload_json"] else {}
            if isinstance(parsed, dict):
                payload = parsed
        except ValueError:
            pass
        run = _latest_run(conn, tid)
        pend_req = 0
        if has_reqs:
            pend_req = conn.execute(
                """SELECT COUNT(*) FROM orchestration_v2_projection_runtime_requests
                   WHERE thread_id = ? AND status = 'pending'""",
                (tid,),
            ).fetchone()[0]
        ms = payload.get("modelSelection") or {}
        if not isinstance(ms, dict):
            ms = {}
        model_id = str(ms.get("model") or "")
        prov = str(row["provider_instance_id"] or ms.get("instanceId") or "")
        last_run = str(run["status"]) if run and run.get("status") else "idle"
        org = payload.get("organization") or {}
        if not isinstance(org, dict):
            org = {}
        settled_at = payload.get("settledAt") or org.get("settledAt")
        pinned = bool(payload.get("pinned") or payload.get("pinnedAt") or org.get("pinned") or org.get("pinnedAt"))
        snoozed = bool(payload.get("snoozedUntil") or org.get("snoozedUntil"))
        out[tid] = {
            "threadId": tid,
            "projectId": row["project_id"],
            "title": row["title"],
            "provider": prov,
            "model": f"{prov}/{model_id}" if prov and model_id else (model_id or ""),
            "status": last_run,
            "latestRunId": run["run_id"] if run else None,
            "requestedAt": run["requested_at"] if run else None,
            "completedAt": run["completed_at"] if run else None,
            "updatedAt": row["updated_at"],
            "archived": bool(row["archived_at"]),
            "deleted": bool(row["deleted_at"]),
            "settled": bool(settled_at),
            "settledAt": settled_at,
            "pinned": pinned,
            "snoozed": snoozed,
            "itemCount": row["item_count"],
            "pendingRequests": int(pend_req),
        }
    return out


def clip_head_tail(
    text: str,
    head: int = LAST_MESSAGE_HEAD,
    tail: int = LAST_MESSAGE_TAIL,
) -> tuple[str, bool]:
    s = (text or "").strip()
    if len(s) <= head + tail:
        return s, False
    return s[:head].rstrip() + " … " + s[-tail:].lstrip(), True


def _extract_message_text(payload_json: str | None) -> str:
    if not payload_json:
        return ""
    try:
        d = json.loads(payload_json)
    except ValueError:
        return ""
    if not isinstance(d, dict):
        return ""
    for key in ("text", "content", "message"):
        val = d.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
        if isinstance(val, list):
            parts = []
            for item in val:
                if isinstance(item, str):
                    parts.append(item)
                elif isinstance(item, dict) and isinstance(item.get("text"), str):
                    parts.append(item["text"])
            joined = "\n".join(p for p in parts if p).strip()
            if joined:
                return joined
    return ""


def query_last_messages(
    conn: sqlite3.Connection,
    threads: dict[str, dict[str, Any]],
    since: dict[str, str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Collect assistant output since last settle/owner message (plus latest run), clipped safely."""
    out: dict[str, dict[str, Any]] = {}
    if not _table_exists(conn, "orchestration_v2_projection_messages"):
        return out
    since_map = since or {}
    for tid, meta in threads.items():
        run_id = meta.get("latestRunId")
        after_iso = since_map.get(tid)
        rows = []
        clipped_by_window = False
        if after_iso:
            rows = conn.execute(
                """SELECT created_at, run_id, payload_json
                   FROM orchestration_v2_projection_messages
                   WHERE thread_id = ? AND role = 'assistant'
                     AND (created_at > ? OR (run_id IS NOT NULL AND run_id = ?))
                   ORDER BY created_at ASC""",
                (tid, after_iso, run_id or ""),
            ).fetchall()
        elif run_id:
            clipped_by_window = True
            rows = conn.execute(
                """SELECT created_at, run_id, payload_json
                   FROM orchestration_v2_projection_messages
                   WHERE thread_id = ? AND role = 'assistant' AND run_id = ?
                   ORDER BY created_at ASC""",
                (tid, run_id),
            ).fetchall()
        else:
            clipped_by_window = True
            rows = conn.execute(
                """SELECT created_at, run_id, payload_json
                   FROM orchestration_v2_projection_messages
                   WHERE thread_id = ? AND role = 'assistant'
                   ORDER BY created_at DESC LIMIT 3""",
                (tid,),
            ).fetchall()
            rows = list(reversed(rows))
        texts = [_extract_message_text(r["payload_json"]) for r in rows]
        combined = "\n\n".join(t for t in texts if t).strip()
        if not combined:
            out[tid] = {"text": None, "clipped": True}
            continue
        clipped_txt, was_clipped = clip_head_tail(combined)
        out[tid] = {"text": clipped_txt, "clipped": bool(was_clipped or clipped_by_window)}
    return out


def query_last_owner_messages(conn: sqlite3.Connection, thread_ids: list[str]) -> dict[str, str]:
    """Newest interactive owner (`createdBy=user`, `creationSource in web/mobile`) message per thread."""
    out: dict[str, str] = {}
    if not _table_exists(conn, "orchestration_v2_projection_messages"):
        return out
    for tid in thread_ids:
        if not tid:
            continue
        rows = conn.execute(
            """SELECT created_at, payload_json FROM orchestration_v2_projection_messages
               WHERE thread_id = ? AND role = 'user'
               ORDER BY created_at DESC""",
            (tid,),
        ).fetchall()
        for r in rows:
            try:
                d = json.loads(r["payload_json"]) if r["payload_json"] else {}
            except ValueError:
                continue
            if isinstance(d, dict) and d.get("createdBy") == "user" and d.get("creationSource") in ("web", "mobile"):
                if r["created_at"]:
                    out[tid] = str(r["created_at"])
                break
    return out


def _decode_sched(raw: str | None) -> dict[str, Any]:
    try:
        d = json.loads(raw) if raw else {}
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def query_scheduled_tasks(conn: sqlite3.Connection, thread_ids: list[str]) -> list[dict[str, Any]]:
    clean_ids = [t for t in thread_ids if t]
    if not clean_ids or not _table_exists(conn, "scheduled_tasks"):
        return []
    ph = ",".join("?" * len(clean_ids))
    rows = conn.execute(
        f"""SELECT task_id, title, prompt, enabled, schedule_json, project_id, thread_id,
                   next_run_at, last_run_at, last_run_status, last_run_error, run_count, thread_mode
            FROM scheduled_tasks WHERE thread_id IN ({ph})""",
        clean_ids,
    ).fetchall()
    return [dict(r, schedule=_decode_sched(r["schedule_json"])) for r in rows]


def query_all_task_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    if not _table_exists(conn, "scheduled_tasks"):
        return []
    rows = conn.execute(
        """SELECT task_id, title, prompt, enabled, schedule_json, project_id, thread_id,
                  next_run_at, last_run_at, last_run_status, last_run_error, run_count, thread_mode
           FROM scheduled_tasks"""
    ).fetchall()
    return [dict(r, schedule=_decode_sched(r["schedule_json"])) for r in rows]


def query_t3_activity(
    t3_db: Path | None,
    reg: list[dict[str, str]],
    now: dt.datetime,
    *,
    router_slug: str = "router",
    recent_owner_min: int = 15,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read active threads (ALL T3 threads), pending webhooks (incl. unbound), and recent owner chats."""
    try:
        conn = open_t3_db(t3_db, cfg=cfg)
    except sqlite3.Error:
        return {"ok": False, "activeThreads": set(), "pendingWebhookSlots": set(), "recentOwnerBots": set()}
    if conn is None:
        return {"ok": False, "activeThreads": set(), "pendingWebhookSlots": set(), "recentOwnerBots": set()}

    active_threads: set[str] = set()
    pending_wh_slots: set[str] = set()
    recent_owner_bots: set[str] = set()
    try:
        if _table_exists(conn, "orchestration_v2_projection_runs"):
            ph = ",".join("?" * len(ACTIVE_RUN_STATES))
            rows = conn.execute(
                f"""SELECT r.thread_id
                    FROM orchestration_v2_projection_runs r
                    INNER JOIN (
                        SELECT thread_id, MAX(ordinal) AS max_ord
                        FROM orchestration_v2_projection_runs
                        GROUP BY thread_id
                    ) latest ON r.thread_id = latest.thread_id AND r.ordinal = latest.max_ord
                    WHERE LOWER(r.status) IN ({ph})""",
                ACTIVE_RUN_STATES,
            ).fetchall()
            active_threads = {row["thread_id"] for row in rows if row["thread_id"]}

        if _table_exists(conn, "scheduled_task_webhook_pending"):
            try:
                p_rows = conn.execute(
                    """SELECT wp.delivery_id, wp.task_id, st.thread_id
                       FROM scheduled_task_webhook_pending wp
                       LEFT JOIN scheduled_tasks st ON st.task_id = wp.task_id"""
                ).fetchall()
                for row in p_rows:
                    if row["thread_id"]:
                        pending_wh_slots.add(row["thread_id"])
                    else:
                        pending_wh_slots.add(f"pending-delivery:{row['delivery_id'] or row['task_id']}")
            except sqlite3.Error:
                pass

        cutoff_utc = (now - dt.timedelta(minutes=recent_owner_min)).astimezone(dt.timezone.utc)
        cutoff_iso = cutoff_utc.strftime("%Y-%m-%dT%H:%M:%S")
        has_msgs = _table_exists(conn, "orchestration_v2_projection_messages")
        for r in reg:
            folder = r["folder"].lower()
            tid = r["threadId"]
            if folder == router_slug.lower() or not tid or not has_msgs:
                continue
            try:
                mrows = conn.execute(
                    """SELECT created_at, payload_json FROM orchestration_v2_projection_messages
                       WHERE thread_id = ? AND role = 'user' AND created_at >= ?
                       ORDER BY created_at DESC""",
                    (tid, cutoff_iso),
                ).fetchall()
            except sqlite3.Error:
                recent_owner_bots.add(folder)
                continue
            for mr in mrows:
                try:
                    d = json.loads(mr["payload_json"]) if mr["payload_json"] else {}
                except ValueError:
                    continue
                if isinstance(d, dict) and d.get("createdBy") == "user" and d.get("creationSource") in ("web", "mobile"):
                    mts = parse_iso(mr["created_at"])
                    if mts is not None and mts.astimezone(dt.timezone.utc) >= cutoff_utc:
                        recent_owner_bots.add(folder)
                        break
    except sqlite3.Error:
        return {"ok": False, "activeThreads": set(), "pendingWebhookSlots": set(), "recentOwnerBots": set()}
    finally:
        conn.close()

    return {
        "ok": True,
        "activeThreads": active_threads,
        "pendingWebhookSlots": pending_wh_slots,
        "recentOwnerBots": recent_owner_bots,
    }


def newest_iso(*values: str | None) -> str | None:
    best_ts: dt.datetime | None = None
    best_raw: str | None = None
    for v in values:
        ts = parse_iso_utc(v)
        if ts is not None and (best_ts is None or ts > best_ts):
            best_ts = ts
            best_raw = v
    return best_raw
