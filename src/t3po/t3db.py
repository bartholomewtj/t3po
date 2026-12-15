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
ACTIVE_WORKFLOW_STATES = ("running", "starting", "queued", "preparing")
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


def query_workflows(conn: sqlite3.Connection) -> dict[str, Any]:
    """Read T3 Durable Workflows state strictly read-only from `statev2.sqlite` (never selects wait tokens).

    Returns `{"available": False, "latest": [], "openAsks": [], "paused": [], "running": []}`
    when the workflow tables are absent (older T3 builds or workspaces without workflows).
    """
    empty: dict[str, Any] = {"available": False, "latest": [], "openAsks": [], "paused": [], "running": []}
    try:
        if not _table_exists(conn, "workflow_runs"):
            return empty
    except sqlite3.Error:
        return empty

    latest: list[dict[str, Any]] = []
    open_asks: list[dict[str, Any]] = []
    paused: list[dict[str, Any]] = []
    running: list[dict[str, Any]] = []
    try:
        rcols = {r[1] for r in conn.execute("PRAGMA table_info(workflow_runs)").fetchall()}
        ver_col = "r.version" if "version" in rcols else "NULL AS version"
        pauses_col = "r.pauses" if "pauses" in rcols else "0 AS pauses"
        held_col = "r.held" if "held" in rcols else "0 AS held"
        ended_col = "r.ended_at" if "ended_at" in rcols else "NULL AS ended_at"
        tags_col = "r.tags_json" if "tags_json" in rcols else "'[]' AS tags_json"
        subj_col = "r.subject_url" if "subject_url" in rcols else "NULL AS subject_url"
        rows = conn.execute(
            f"""SELECT r.run_id, r.workflow, {ver_col}, r.title, r.status, r.detail,
                       {pauses_col}, {held_col}, r.started_at, r.updated_at, {ended_col},
                       {tags_col}, {subj_col}
                FROM workflow_runs r
                INNER JOIN (
                    SELECT workflow, MAX(started_at) AS max_started
                    FROM workflow_runs
                    GROUP BY workflow
                ) m ON r.workflow = m.workflow AND r.started_at = m.max_started
                ORDER BY r.workflow ASC, r.updated_at DESC"""
        ).fetchall()
        seen_wf: set[str] = set()
        for row in rows:
            wf = str(row["workflow"] or "")
            if not wf or wf in seen_wf:
                continue
            seen_wf.add(wf)
            tags: list[str] = []
            try:
                raw_tags = json.loads(row["tags_json"]) if row["tags_json"] else []
                if isinstance(raw_tags, list):
                    tags = [str(x) for x in raw_tags]
            except ValueError:
                pass
            latest.append(
                {
                    "runId": row["run_id"],
                    "workflow": wf,
                    "version": row["version"],
                    "title": row["title"] or wf,
                    "status": str(row["status"] or "unknown").lower(),
                    "detail": row["detail"] or "",
                    "pauses": int(row["pauses"] or 0),
                    "held": bool(row["held"]),
                    "startedAt": row["started_at"],
                    "updatedAt": row["updated_at"],
                    "endedAt": row["ended_at"],
                    "tags": tags,
                    "subjectUrl": row["subject_url"],
                }
            )

        for row in conn.execute(
            f"""SELECT run_id, workflow, title, status, detail, {pauses_col.replace("r.", "")},
                       {held_col.replace("r.", "")}, started_at, updated_at
                FROM workflow_runs
                WHERE LOWER(status) IN ('paused', 'running')
                ORDER BY updated_at DESC"""
        ).fetchall():
            st = str(row["status"] or "").lower()
            entry = {
                "runId": row["run_id"],
                "workflow": row["workflow"],
                "title": row["title"] or row["workflow"],
                "status": st,
                "detail": row["detail"] or "",
                "pauses": int(row["pauses"] or 0),
                "held": bool(row["held"]),
                "startedAt": row["started_at"],
                "updatedAt": row["updated_at"],
            }
            if st == "paused":
                paused.append(entry)
            elif st == "running":
                running.append(entry)

        if _table_exists(conn, "workflow_waits"):
            try:
                wrows = conn.execute(
                    """SELECT w.run_id, w.name, w.workflow, w.request_json, w.deadline, w.opened_at,
                              r.title AS run_title
                       FROM workflow_waits w
                       INNER JOIN workflow_runs r ON r.run_id = w.run_id
                       WHERE w.signalled_at IS NULL
                         AND w.request_json IS NOT NULL
                         AND LOWER(r.status) = 'waiting'
                       ORDER BY (w.deadline IS NULL), w.deadline ASC, w.opened_at ASC"""
                ).fetchall()
                for w in wrows:
                    req: dict[str, Any] = {}
                    try:
                        parsed = json.loads(w["request_json"]) if w["request_json"] else {}
                        if isinstance(parsed, dict):
                            req = parsed
                    except ValueError:
                        pass
                    raw_data = req.get("data")
                    data_obj: dict[str, Any] = raw_data if isinstance(raw_data, dict) else {}
                    choices = (
                        [str(c) for c in (req.get("choices") or [])] if isinstance(req.get("choices"), list) else []
                    )
                    summary = ""
                    for key in ("reclaim", "proposedAction", "summary", "notes"):
                        val = data_obj.get(key)
                        if isinstance(val, str) and val.strip():
                            summary = val.strip()
                            break
                    if len(summary) > 180:
                        summary = summary[:179] + "…"
                    open_asks.append(
                        {
                            "runId": w["run_id"],
                            "waitName": w["name"],
                            "workflow": w["workflow"],
                            "runTitle": w["run_title"] or w["workflow"],
                            "title": str(req.get("title") or w["name"] or "Workflow approval"),
                            "kind": str(req.get("kind") or ""),
                            "choices": choices,
                            "summary": summary,
                            "openedAt": w["opened_at"],
                            "deadline": w["deadline"],
                        }
                    )
            except sqlite3.Error:
                open_asks = []
    except sqlite3.Error:
        return empty

    return {
        "available": True,
        "latest": latest,
        "openAsks": open_asks,
        "paused": paused,
        "running": running,
    }


def query_t3_activity(
    t3_db: Path | None,
    reg: list[dict[str, str]],
    now: dt.datetime,
    *,
    router_slug: str = "router",
    recent_owner_min: int = 15,
    cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read active registered bot threads, running durable workflows (deduped), pending webhooks, and recent owner chats."""
    empty: dict[str, Any] = {
        "ok": False,
        "activeThreads": set(),
        "activeWorkflowSlots": set(),
        "allActiveThreads": set(),
        "pendingWebhookSlots": set(),
        "recentOwnerBots": set(),
    }
    try:
        conn = open_t3_db(t3_db, cfg=cfg)
    except sqlite3.Error:
        return empty
    if conn is None:
        return empty

    reg_tids = {r["threadId"] for r in reg if r.get("threadId")}
    all_active_threads: set[str] = set()
    active_bot_threads: set[str] = set()
    active_workflow_slots: set[str] = set()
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
            all_active_threads = {row["thread_id"] for row in rows if row["thread_id"]}
            active_bot_threads = all_active_threads & reg_tids

        # Count actively running durable workflows (excluding waiting/paused/completed/skipped runs),
        # deduplicating any workflow step currently driving an active registered bot thread.
        if _table_exists(conn, "workflow_runs"):
            try:
                wph = ",".join("?" * len(ACTIVE_WORKFLOW_STATES))
                w_rows = conn.execute(
                    f"SELECT run_id FROM workflow_runs WHERE LOWER(status) IN ({wph})",
                    ACTIVE_WORKFLOW_STATES,
                ).fetchall()
                running_wf_ids = [row["run_id"] for row in w_rows if row["run_id"]]
                wf_step_threads: dict[str, str] = {}
                if running_wf_ids and _table_exists(conn, "workflow_steps"):
                    rph = ",".join("?" * len(running_wf_ids))
                    for srow in conn.execute(
                        f"""SELECT run_id, thread_id FROM workflow_steps
                            WHERE run_id IN ({rph}) AND LOWER(status) = 'running' AND thread_id IS NOT NULL""",
                        running_wf_ids,
                    ).fetchall():
                        if srow["thread_id"] in active_bot_threads:
                            wf_step_threads[srow["run_id"]] = srow["thread_id"]
                for rid in running_wf_ids:
                    active_workflow_slots.add(wf_step_threads.get(rid) or f"workflow:{rid}")
            except sqlite3.Error:
                pass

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
                if (
                    isinstance(d, dict)
                    and d.get("createdBy") == "user"
                    and d.get("creationSource") in ("web", "mobile")
                ):
                    mts = parse_iso(mr["created_at"])
                    if mts is not None and mts.astimezone(dt.timezone.utc) >= cutoff_utc:
                        recent_owner_bots.add(folder)
                        break
    except sqlite3.Error:
        return empty
    finally:
        conn.close()

    return {
        "ok": True,
        "activeThreads": active_bot_threads,
        "activeWorkflowSlots": active_workflow_slots,
        "allActiveThreads": all_active_threads,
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
