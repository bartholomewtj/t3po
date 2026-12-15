"""Deterministic local plumbing for t3po (zero LLM tokens).

Provides:
  - `collect_status` / `persist_status` (read-only T3 statev2.sqlite + bus.sqlite)
  - `compute_settle_candidates` (fail-closed quiet worker thread sweep)
  - `compute_tasks_drift` (task markdown header + prompt fence + W-WAKE parity)
  - `write_snapshot` / `snapshot_all_bots` (bounded/fenced `state/journal-auto.md` + Claude Code hook output)
"""

from __future__ import annotations

import datetime as dt
import json
import re
import secrets
import sqlite3
import sys
from pathlib import Path
from typing import Any

from . import bus, t3db
from .config import load_config, now_local, router_state_dir
from .config import router_slug as cfg_router_slug
from .core import (
    BOT_SLUG_RE,
    flag,
    fmt_iso,
    md_parts,
    parse_iso_utc,
    parse_registry,
    read_text,
    unfenced_lines,
    write_atomic,
)

DB_EXIT = 2
DRIFT_EXIT = 1
SIZE_BUDGETS = (("state/last-run.md", 20), ("state/journal.md", 40))
DESK_BUDGET = 40
MEMORY_BYTES = 4096
SETTLE_SEEN = "settle-seen.json"
SETTLE_STATES = {"completed", "idle"}
HANDOFF_RUN_SLACK_S = 120
PASSIVE_MAX_ITEMS = 5
PASSIVE_MAX_BYTES = 1024

TASK_STATUSES = {"active", "paused", "retired"}
_HDR_RE = re.compile(r"^-\s+\*\*([A-Za-z]+):\*\*\s*(.*?)\s*$")
DAY_NUM = {"sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6}
_DAYS_TOKEN = r"([A-Za-z]{3,9}(?:\s*[-–,]\s*[A-Za-z]{3,9})*)"


def _clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: max(1, n - 1)] + "…"


# ---------- settle-seen persistence ----------


def load_settle_seen(
    root: Path | str, state_dir: Path | None = None, cfg: dict[str, Any] | None = None
) -> dict[str, str]:
    d = state_dir if state_dir is not None else router_state_dir(root, cfg)
    try:
        raw = json.loads(read_text(d / SETTLE_SEEN))
        return (
            {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, str)} if isinstance(raw, dict) else {}
        )
    except (OSError, ValueError):
        return {}


def record_settle_seen(
    root: Path | str,
    data: dict[str, Any],
    state_dir: Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> None:
    if not data.get("dbConnected"):
        return
    d = state_dir if state_dir is not None else router_state_dir(root, cfg)
    seen = load_settle_seen(root, state_dir=d, cfg=cfg)
    changed = False
    for b in data.get("bots", []):
        tid, at = b.get("threadId"), b.get("settledAt")
        new_ts = parse_iso_utc(at) if isinstance(at, str) else None
        if not tid or new_ts is None:
            continue
        old_ts = parse_iso_utc(seen.get(tid))
        if old_ts is None or new_ts > old_ts:
            seen[tid] = at
            changed = True
    if changed:
        write_atomic(d / SETTLE_SEEN, json.dumps(seen, indent=2, sort_keys=True) + "\n")


# ---------- inbox & size scans ----------


def _open_bus_ro(root: Path) -> tuple[sqlite3.Connection | None, str]:
    p = bus.db_path(root)
    if not p.is_file():
        return None, ""
    try:
        return bus.connect(p, readonly=True), ""
    except sqlite3.Error as e:
        return None, f"bus.sqlite unreadable ({type(e).__name__}: {e})"


def scan_bus_inboxes(
    root: Path,
    reg: list[dict[str, str]],
    *,
    now: dt.datetime,
    stale_minutes: int = 120,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]], str]:
    """Return (pending_now_by_bot, stale_items, bus_error). Passive items never block settling or stale-alert."""
    by_bot: dict[str, list[dict[str, Any]]] = {r["folder"].lower(): [] for r in reg}
    stale: list[dict[str, Any]] = []
    conn, err = _open_bus_ro(root)
    if err or conn is None:
        return by_bot, stale, err
    now_utc = now.astimezone(dt.timezone.utc)
    try:
        rows = conn.execute(
            """SELECT id, from_bot, to_bot, kind, priority, status, created_at, subject
               FROM messages
               WHERE status IN ('pending', 'woken') AND wake_class = 'now'
               ORDER BY created_at ASC"""
        ).fetchall()
    except sqlite3.Error as e:
        return by_bot, stale, f"bus.sqlite query failed ({type(e).__name__})"
    finally:
        conn.close()

    for row in rows:
        folder = str(row["to_bot"]).lower()
        created_utc = parse_iso_utc(row["created_at"])
        age_min = int((now_utc - created_utc).total_seconds() // 60) if created_utc else 0
        rec = {
            "id": row["id"],
            "from": row["from_bot"],
            "to": folder,
            "kind": row["kind"],
            "priority": row["priority"],
            "status": row["status"],
            "ageMinutes": max(0, age_min),
            "subject": row["subject"],
        }
        by_bot.setdefault(folder, []).append(rec)
        if age_min >= stale_minutes:
            stale.append({"bot": folder, "id": row["id"], "ageMinutes": age_min, "status": row["status"]})
    return by_bot, stale, ""


def scan_size_warnings(root: Path, reg: list[dict[str, str]], cfg: dict[str, Any]) -> list[str]:
    warnings: list[str] = []
    rslug = cfg_router_slug(cfg)
    for r in reg:
        folder = r["folder"]
        bot_dir = root / folder
        mem = bot_dir / "memory.md"
        if mem.is_file():
            sz = mem.stat().st_size
            if sz > MEMORY_BYTES:
                warnings.append(f"{folder}/memory.md is {sz} bytes (budget {MEMORY_BYTES})")
        for rel, max_lines in SIZE_BUDGETS:
            p = bot_dir / rel
            if p.is_file():
                n = len(read_text(p).splitlines())
                if n > max_lines:
                    warnings.append(f"{folder}/{rel} is {n} lines (budget {max_lines})")
    desk_dir = root / rslug / "state" / "desk"
    if desk_dir.is_dir():
        for dp in sorted(desk_dir.glob("*.md")):
            n = len(read_text(dp).splitlines())
            if n > DESK_BUDGET:
                warnings.append(f"{rslug}/state/desk/{dp.name} is {n} lines (budget {DESK_BUDGET})")
    return warnings


# ---------- tasks drift ----------


def parse_days(tok: str) -> tuple[int, ...] | None:
    t = tok.strip().lower()
    if t in ("daily", "everyday"):
        return None
    if t in ("weekdays", "weekday"):
        return (1, 2, 3, 4, 5)
    if t in ("weekends", "weekend"):
        return (0, 6)
    days: set[int] = set()
    for part in re.split(r"\s*,\s*", t):
        ends = [x.strip()[:3] for x in re.split(r"\s*[-–]\s*", part)]
        if any(e not in DAY_NUM for e in ends) or len(ends) > 2:
            raise ValueError(f"unknown days '{tok}'")
        if len(ends) == 1:
            days.add(DAY_NUM[ends[0]])
        else:
            a, b = DAY_NUM[ends[0]], DAY_NUM[ends[1]]
            i = a
            while True:
                days.add(i)
                if i == b:
                    break
                i = (i + 1) % 7
    return None if len(days) == 7 else tuple(sorted(days))


def parse_schedule_spec(s: str) -> dict[str, Any] | None:
    s = (s or "").strip()
    m = re.match(r"(?i)^fixed_time\s+(\d{1,2}):(\d{2})\s+" + _DAYS_TOKEN, s)
    if m:
        hh, mm = int(m.group(1)), int(m.group(2))
        if not (0 <= hh <= 23 and 0 <= mm <= 59):
            return None
        try:
            days = parse_days(m.group(3))
        except ValueError:
            return None
        return {"type": "fixed_time", "time": f"{hh:02d}:{mm:02d}", "days": days}
    m = re.match(r"(?i)^interval\s+(\d+(?:\.\d+)?)\s*([hm])\b", s)
    if m:
        val = float(m.group(1))
        hours = val if m.group(2).lower() == "h" else val / 60.0
        if hours * 60.0 < 1.0:
            return None
        return {"type": "interval", "hours": hours}
    m = re.match(r"(?i)^once\s+`?(\S+?)`?(?:\s|$)", s)
    if m:
        at = parse_iso_utc(m.group(1))
        return {"type": "once", "at": at} if at else None
    if re.match(r"(?i)^webhook\b", s):
        return {"type": "webhook"}
    return None


def live_schedule(obj: dict[str, Any]) -> tuple[str, Any]:
    t = obj.get("type")
    if t == "fixed_time":
        m = re.match(r"^(\d{1,2}):(\d{2})", str(obj.get("timeOfDay") or ""))
        if not m:
            return "unverifiable", "fixed_time without readable timeOfDay"
        wd = obj.get("weekdays")
        if wd is None or (isinstance(wd, list) and len(wd) == 0):
            days = None
        elif isinstance(wd, list) and all(isinstance(x, int) and 0 <= x <= 6 for x in wd):
            days = None if len(set(wd)) == 7 else tuple(sorted(set(wd)))
        else:
            return "unverifiable", "fixed_time weekdays in unknown shape"
        return "ok", {"type": "fixed_time", "time": f"{int(m.group(1)):02d}:{m.group(2)}", "days": days}
    if t == "interval":
        for key, per_hour in (
            ("intervalMs", 3_600_000),
            ("everyMs", 3_600_000),
            ("intervalMinutes", 60),
            ("everyMinutes", 60),
            ("intervalHours", 1),
            ("everyHours", 1),
            ("hours", 1),
        ):
            v = obj.get(key)
            if isinstance(v, (int, float)) and v > 0:
                return "ok", {"type": "interval", "hours": v / per_hour}
        return "unverifiable", "interval in unknown shape"
    if t == "once":
        at = parse_iso_utc(obj.get("runAt"))
        return ("ok", {"type": "once", "at": at}) if at else ("unverifiable", "once without readable runAt")
    if t == "webhook":
        return "ok", {"type": "webhook"}
    return "unverifiable", f"unknown schedule type {t!r}"


def norm_prompt(s: str) -> str:
    lines = [ln.rstrip() for ln in str(s).replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return "\n".join(lines).strip("\n")


def check_task_structure(text: str) -> tuple[list[str], list[str]]:
    problems: list[str] = []
    prompt_fences: list[str] = []
    steps = prompt = 0
    sec: str | None = None
    for part in md_parts(text):
        if part[0] == "text":
            line = part[1]
            if line.startswith("## "):
                sec = line[3:].strip().lower()
                if sec == "prompt":
                    prompt += 1
            if line.rstrip() == "## Steps":
                steps += 1
            continue
        _, opener, body, closed = part
        if not closed:
            problems.append(f"unclosed code fence '{_clip(opener.strip(), 20)}'")
        if sec == "prompt":
            prompt_fences.append(norm_prompt("\n".join(body)))
    if prompt > 1:
        problems.append(f"{prompt} '## Prompt' sections (want 1)")
    if prompt and not prompt_fences:
        problems.append("'## Prompt' section has no fenced block")
    elif len(prompt_fences) > 1:
        problems.append(f"'## Prompt' section has {len(prompt_fences)} fenced blocks (want 1)")
    if steps != 1:
        problems.append(f"{steps} '## Steps' lines outside code fences (want exactly 1)")
    return problems, prompt_fences


def parse_task_file(path: Path) -> dict[str, Any]:
    try:
        text = read_text(path)
    except OSError as e:
        return {
            "file": path.name,
            "id": path.stem,
            "fields": {},
            "status": "",
            "taskId": "",
            "title": "",
            "thread": "",
            "schedule": None,
            "errors": [f"unreadable: {type(e).__name__}"],
            "structure": [],
            "prompt": None,
        }
    fields: dict[str, str] = {}
    in_header = True
    structure, prompt_blocks = check_task_structure(text)
    for line in unfenced_lines(text):
        if line.startswith("## "):
            in_header = False
            continue
        if in_header:
            m = _HDR_RE.match(line)
            if m:
                fields[m.group(1)] = m.group(2).strip().strip("`")
    errors: list[str] = []
    status = fields.get("status", "").lower()
    if status not in TASK_STATUSES:
        errors.append(f"invalid status {status!r}")
    sched = parse_schedule_spec(fields.get("schedule", ""))
    if status != "retired" and sched is None:
        errors.append(f"unreadable schedule {fields.get('schedule', '')!r}")
    return {
        "file": path.name,
        "id": path.stem,
        "fields": fields,
        "status": status,
        "taskId": fields.get("scheduledTaskId", ""),
        "title": fields.get("title", ""),
        "thread": fields.get("thread", ""),
        "schedule": sched,
        "errors": errors,
        "structure": structure,
        "prompt": prompt_blocks[0] if len(prompt_blocks) == 1 else None,
    }


def _check_wwake_live(live: dict[str, Any], *, is_router: bool) -> list[str]:
    issues: list[str] = []
    sched = live.get("schedule") or {}
    if sched.get("type") != "webhook":
        issues.append("W-WAKE live schedule is not webhook")
        return issues
    filters = sched.get("filters") or []
    want_filter = {"path": "body.wake", "op": "equals", "value": "now"}
    if not any(isinstance(f, dict) and all(f.get(k) == v for k, v in want_filter.items()) for f in filters):
        issues.append("W-WAKE missing filter body.wake == 'now'")
    dedupe = sched.get("dedupe") or {}
    if dedupe.get("replayKey") != "{{body.attemptId}}":
        issues.append("W-WAKE missing dedupe.replayKey == '{{body.attemptId}}'")
    if dedupe.get("coalesceWindowSeconds"):
        issues.append("W-WAKE should not set coalesceWindowSeconds (coalescing lives in bus.sqlite)")
    max_age = sched.get("maxDeliveryAgeMinutes")
    if max_age != 10:
        issues.append(f"W-WAKE maxDeliveryAgeMinutes is {max_age!r} (want 10)")
    tmode = str(live.get("thread_mode") or "").lower()
    want_mode = "continue" if is_router else "fresh_session"
    if tmode and tmode != want_mode:
        issues.append(f"W-WAKE thread_mode is {tmode!r} (want {want_mode!r})")
    return issues


def compute_tasks_drift(
    root: Path | str,
    conn: sqlite3.Connection | None,
    reg: list[dict[str, str]],
    cfg: dict[str, Any],
) -> dict[str, Any]:
    r = Path(root)
    rslug = cfg_router_slug(cfg)
    if conn is None:
        return {"dbConnected": False, "driftCount": 0, "items": []}

    live_rows = t3db.query_all_task_rows(conn)
    live_by_id = {row["task_id"]: row for row in live_rows}
    reg_threads = {row["threadId"]: row["folder"].lower() for row in reg if row.get("threadId")}
    folder_tid = {row["folder"].lower(): row["threadId"] for row in reg if row.get("threadId")}
    claimed_ids: set[str] = set()
    items: list[dict[str, Any]] = []

    for b in reg:
        folder = b["folder"]
        is_router = folder.lower() == rslug
        tasks_dir = r / folder / "tasks"
        if not tasks_dir.is_dir():
            continue
        for tf in sorted(tasks_dir.glob("*.md")):
            parsed = parse_task_file(tf)
            tid_task = parsed["taskId"]
            status = parsed["status"]
            rel = f"{folder}/tasks/{tf.name}"
            for e in parsed["errors"]:
                items.append({"file": rel, "kind": "header", "detail": e})
            for s_err in parsed["structure"]:
                if status == "retired" and "'## Steps'" in s_err:
                    continue
                items.append({"file": rel, "kind": "structure", "detail": s_err})
            if status == "retired":
                continue
            if not tid_task or tid_task in ("pending", "none", "-"):
                if status == "active":
                    items.append({"file": rel, "kind": "unwired", "detail": "active task has no scheduledTaskId yet"})
                continue
            claimed_ids.add(tid_task)
            live = live_by_id.get(tid_task)
            if live is None:
                items.append(
                    {"file": rel, "kind": "missing_live", "detail": f"scheduledTaskId {tid_task} not in T3 DB"}
                )
                continue
            want_enabled = status == "active"
            if bool(live.get("enabled")) != want_enabled:
                items.append(
                    {
                        "file": rel,
                        "kind": "enabled",
                        "detail": f"file status={status} vs live enabled={bool(live.get('enabled'))}",
                    }
                )
            if parsed["title"] and live.get("title") != parsed["title"]:
                items.append(
                    {
                        "file": rel,
                        "kind": "title",
                        "detail": f"file title {parsed['title']!r} vs live {live.get('title')!r}",
                    }
                )
            expected_tid = folder_tid.get(folder.lower())
            if expected_tid and (live.get("thread_id") or "") != expected_tid:
                items.append(
                    {
                        "file": rel,
                        "kind": "thread",
                        "detail": f"bound to thread {live.get('thread_id') or 'UNBOUND'} instead of {expected_tid}",
                    }
                )
            ls_kind, ls_val = live_schedule(live.get("schedule") or {})
            if ls_kind != "ok":
                items.append({"file": rel, "kind": "schedule", "detail": str(ls_val)})
            elif parsed["schedule"] is not None and ls_val != parsed["schedule"]:
                items.append(
                    {
                        "file": rel,
                        "kind": "schedule",
                        "detail": f"file schedule {parsed['schedule']} vs live {ls_val}",
                    }
                )
            if parsed["prompt"] is not None and norm_prompt(live.get("prompt") or "") != parsed["prompt"]:
                items.append({"file": rel, "kind": "prompt", "detail": "live prompt differs from ## Prompt block"})
            if parsed["id"].upper() == "W-WAKE":
                for w_err in _check_wwake_live(live, is_router=is_router):
                    items.append({"file": rel, "kind": "wwake", "detail": w_err})

    # Unlisted live tasks bound to any registered bot thread
    for row in live_rows:
        if row["task_id"] in claimed_ids:
            continue
        owner_folder = reg_threads.get(row.get("thread_id") or "")
        if owner_folder:
            items.append(
                {
                    "file": f"{owner_folder}/tasks/",
                    "kind": "extra_live",
                    "detail": f"live T3 task '{row.get('title')}' ({row['task_id']}) has no tasks/*.md file",
                }
            )

    return {"dbConnected": True, "driftCount": len(items), "items": items}


# ---------- collect & persist status ----------


def collect_status(
    root: Path | str,
    *,
    db_path: Path | None = None,
    last_messages: bool = False,
    skip_probes: set[str] | tuple[str, ...] = (),
    now: dt.datetime | None = None,
    schtasks_fn=None,
    stale_minutes: int = 120,
) -> dict[str, Any]:
    r = Path(root)
    cfg = load_config(r)
    t = now if now is not None else now_local(cfg)
    reg = parse_registry(r / "registry.md")
    tids = [row["threadId"] for row in reg if row.get("threadId")]

    db_connected = False
    db_error = ""
    t3_threads: dict[str, dict[str, Any]] = {}
    t3_tasks: list[dict[str, Any]] = []
    workflows_info: dict[str, Any] = {"available": False, "latest": [], "openAsks": [], "paused": [], "running": []}
    last_msgs: dict[str, dict[str, Any]] = {}
    owner_msgs: dict[str, str] = {}
    drift: dict[str, Any] = {"dbConnected": False, "driftCount": 0, "items": []}

    conn: sqlite3.Connection | None = None
    try:
        conn = t3db.open_t3_db(db_path, cfg=cfg)
        if conn is not None:
            db_connected = True
            t3_threads = t3db.query_t3_threads(conn, tids)
            t3_tasks = t3db.query_scheduled_tasks(conn, tids)
            workflows_info = t3db.query_workflows(conn)
            drift = compute_tasks_drift(r, conn, reg, cfg)
            if last_messages:
                owner_msgs = t3db.query_last_owner_messages(conn, tids)
                seen = load_settle_seen(r, cfg=cfg)
                since = {tid: t3db.newest_iso(seen.get(tid), owner_msgs.get(tid)) for tid in tids}
                since_clean = {k: v for k, v in since.items() if v}
                last_msgs = t3db.query_last_messages(conn, t3_threads, since=since_clean)
        else:
            db_error = "T3 statev2.sqlite not found"
    except sqlite3.Error as e:
        db_error = f"T3 statev2.sqlite unreadable ({type(e).__name__}: {e})"
    finally:
        if conn is not None:
            conn.close()

    tasks_by_tid: dict[str, list[dict[str, Any]]] = {}
    failed_tasks: list[dict[str, Any]] = []
    for task in t3_tasks:
        tasks_by_tid.setdefault(task.get("thread_id") or "", []).append(task)
        if task.get("enabled") and str(task.get("last_run_status") or "").lower() in ("failed", "error"):
            failed_tasks.append(
                {
                    "taskId": task["task_id"],
                    "title": task.get("title") or task["task_id"],
                    "threadId": task.get("thread_id"),
                    "lastRunAt": task.get("last_run_at"),
                    "lastRunError": task.get("last_run_error") or "failed",
                }
            )

    pending_by_bot, stale_inboxes, bus_err = scan_bus_inboxes(r, reg, now=t, stale_minutes=stale_minutes)
    size_warnings = scan_size_warnings(r, reg, cfg)

    bots_out: list[dict[str, Any]] = []
    thread_status: dict[str, str] = {}
    for row in reg:
        folder = row["folder"]
        tid = row["threadId"]
        meta = t3_threads.get(tid, {})
        st = meta.get("status", "unknown")
        if tid:
            thread_status[tid] = st
        btasks = tasks_by_tid.get(tid, [])
        bfailed = [
            {
                "taskId": x["task_id"],
                "title": x.get("title"),
                "lastRunAt": x.get("last_run_at"),
                "lastRunError": x.get("last_run_error"),
            }
            for x in btasks
            if x.get("enabled") and str(x.get("last_run_status") or "").lower() in ("failed", "error")
        ]
        bots_out.append(
            {
                "name": row["name"],
                "folder": folder,
                "threadId": tid,
                "projectId": meta.get("projectId") or ((cfg.get("bots") or {}).get(folder, {}).get("project_id") or ""),
                "model": meta.get("model") or row.get("model") or "",
                "status": st,
                "requestedAt": meta.get("requestedAt"),
                "completedAt": meta.get("completedAt"),
                "updatedAt": meta.get("updatedAt"),
                "settled": bool(meta.get("settled")),
                "settledAt": meta.get("settledAt"),
                "pinned": bool(meta.get("pinned")),
                "snoozed": bool(meta.get("snoozed")),
                "pendingRequests": int(meta.get("pendingRequests", 0)),
                "pendingInbox": pending_by_bot.get(folder.lower(), []),
                "failedTasks": bfailed,
                "taskCount": len(btasks),
            }
        )

    from . import dispatch as _dispatch

    failed_probes = _dispatch.check_probe_heartbeats(
        r,
        t,
        schtasks_fn=schtasks_fn,
        skip_probe_ids=set(skip_probes),
    )

    out: dict[str, Any] = {
        "generatedAt": fmt_iso(t),
        "dbConnected": db_connected,
        "dbError": db_error,
        "busError": bus_err,
        "bots": bots_out,
        "threadStatus": thread_status,
        "failedTasks": failed_tasks,
        "staleInboxes": stale_inboxes,
        "failedProbes": failed_probes,
        "skippedProbes": sorted(set(skip_probes)),
        "tasksDrift": drift,
        "sizeWarnings": size_warnings,
    }
    if workflows_info.get("available"):
        out["workflows"] = workflows_info
    if last_messages:
        out["lastMessages"] = last_msgs
        out["ownerMessages"] = owner_msgs
    return out


def persist_status(
    root: Path | str,
    data: dict[str, Any],
    *,
    state_dir: Path | None = None,
    record_settle: bool | None = None,
) -> None:
    r = Path(root)
    cfg = load_config(r)
    d = state_dir if state_dir is not None else router_state_dir(r, cfg)
    clean = {k: v for k, v in data.items() if k not in ("lastMessages", "ownerMessages")}
    write_atomic(d / "thread-status.json", json.dumps(clean["threadStatus"], indent=2, sort_keys=True) + "\n")
    write_atomic(d / "botd-status.json", json.dumps(clean, indent=2, ensure_ascii=False) + "\n")
    do_settle = (state_dir is None) if record_settle is None else record_settle
    if do_settle:
        record_settle_seen(r, clean, state_dir=d, cfg=cfg)


# ---------- settle candidates (fail-closed) ----------


def _handoffs_to_router(root: Path, cfg: dict[str, Any]) -> tuple[dict[str, list[dict[str, Any]]], str]:
    rslug = cfg_router_slug(cfg)
    conn, err = _open_bus_ro(root)
    if err:
        return {}, err
    if conn is None:
        return {}, ""
    out: dict[str, list[dict[str, Any]]] = {}
    try:
        rows = conn.execute(
            """SELECT id, from_bot, created_at, owner_view, needs_owner, status
               FROM messages WHERE LOWER(to_bot) = ? ORDER BY created_at ASC""",
            (rslug,),
        ).fetchall()
    except sqlite3.Error as e:
        return {}, f"bus.sqlite query failed ({type(e).__name__})"
    finally:
        conn.close()
    for row in rows:
        frm = str(row["from_bot"] or "").lower()
        if not frm:
            continue
        out.setdefault(frm, []).append(
            {
                "id": row["id"],
                "from": frm,
                "created": row["created_at"] or "",
                "ownerView": bool(row["owner_view"]),
                "needsOwner": bool(row["needs_owner"]),
                "resolved": row["status"] in ("acked", "blocked", "dead"),
            }
        )
    return out, ""


def compute_settle_candidates(
    root: Path | str,
    data: dict[str, Any],
    *,
    min_idle_minutes: int | None = None,
    settle_seen: dict[str, str] | None = None,
    now: dt.datetime | None = None,
    respect_policy: bool = True,
) -> list[dict[str, Any]]:
    """Fail-closed quiet worker thread sweep. Router thread is never auto-settled."""
    r = Path(root)
    cfg = load_config(r)
    if respect_policy and not (cfg.get("policy") or {}).get("auto_settle", True):
        return []
    if not data.get("dbConnected") or data.get("busError"):
        return []
    all_ho, bus_err = _handoffs_to_router(r, cfg)
    if bus_err:
        return []

    rslug = cfg_router_slug(cfg)
    min_idle = (
        int(min_idle_minutes)
        if min_idle_minutes is not None
        else int((cfg.get("policy") or {}).get("auto_settle_min_idle_min", 5))
    )
    now_utc = (now or now_local(cfg)).astimezone(dt.timezone.utc)
    msgs = data.get("lastMessages") or {}
    owner_msgs = data.get("ownerMessages") or {}
    seen = load_settle_seen(r, cfg=cfg) if settle_seen is None else settle_seen

    candidates: list[dict[str, Any]] = []
    for b in data.get("bots", []):
        if str(b.get("folder") or "").lower() == rslug:
            continue
        if b.get("settled") or b.get("pinned") or b.get("snoozed"):
            continue
        if str(b.get("status", "")).lower() not in SETTLE_STATES:
            continue
        if int(b.get("pendingRequests", 0)) > 0:
            continue
        if b.get("pendingInbox"):
            continue
        ts = parse_iso_utc(b.get("completedAt") or b.get("updatedAt"))
        if ts is None:
            continue
        idle_min = int((now_utc - ts).total_seconds() // 60)
        if idle_min < min_idle:
            continue
        tid = b.get("threadId")
        if not tid:
            continue
        run_start = parse_iso_utc(b.get("requestedAt"))
        cleared = [t for t in (parse_iso_utc(seen.get(tid)), parse_iso_utc(owner_msgs.get(tid))) if t is not None]
        mine = all_ho.get(str(b["folder"]).lower(), [])
        blocked = False
        current_ids: list[str] = []
        for ho in mine:
            ho_ts = parse_iso_utc(ho.get("created"))
            current = run_start is None or ho_ts is None or (run_start - ho_ts).total_seconds() <= HANDOFF_RUN_SLACK_S
            if current:
                current_ids.append(str(ho.get("id") or "?"))
            need_view = flag(ho.get("ownerView"))
            need_dec = flag(ho.get("needsOwner"))
            if not (need_view or need_dec):
                continue
            if need_view:
                # owner_view stays held while current-run OR until cleared in the worker thread itself.
                if current or ho_ts is None or not any(c > ho_ts for c in cleared):
                    blocked = True
                    break
            elif need_dec:
                # needs_owner (without owner_view) unblocks as soon as resolved (acked) in the router thread.
                if not ho.get("resolved") and (current or ho_ts is None or not any(c > ho_ts for c in cleared)):
                    blocked = True
                    break
        if blocked:
            continue
        if current_ids:
            reason = f"bus message {', '.join(current_ids)}, no owner_view/needs_owner"
        elif mine:
            reason = "quiet run; earlier router messages unflagged or cleared"
        else:
            reason = "quiet run, no message to router"
        m = msgs.get(tid)
        candidates.append(
            {
                "name": b["name"],
                "folder": b["folder"],
                "threadId": tid,
                "idleMinutes": idle_min,
                "reason": reason,
                "lastMessage": m["text"] if m else None,
                "clipped": bool(m.get("clipped")) if m else True,
            }
        )
    return candidates


# ---------- deterministic snapshots ----------

JOURNAL_HOOK_HEAD = 10
JOURNAL_HOOK_TAIL = 25


def clip_journal_lines(text: str, *, head: int = JOURNAL_HOOK_HEAD, tail: int = JOURNAL_HOOK_TAIL) -> str:
    """Keep both top header/state lines and newest tail lines so SessionStart/PreCompact
    never drops recent entries when `state/journal.md` grows past its 40-line budget."""
    lines = str(text or "").strip().splitlines()
    if len(lines) <= head + tail:
        return "\n".join(lines)
    omitted = len(lines) - head - tail
    return "\n".join(
        [
            *lines[:head],
            f"... ({omitted} middle line(s) omitted; trim state/journal.md <= 40 lines) ...",
            *lines[-tail:],
        ]
    )


def _sync_memlog_best_effort(root: Path, slug: str, *, t3_db: Path | None = None) -> None:
    try:
        from . import memlog as _memlog

        _memlog.sync_bot(root, slug, t3_db=t3_db)
    except Exception:  # noqa: BLE001
        pass


def _memlog_l1_lines(root: Path, slug: str) -> list[str]:
    try:
        from . import memlog as _memlog

        launcher = root / "bin" / "t3po.py"
        if launcher.is_file():
            py_cmd = "python" if sys.platform == "win32" else "python3"
            cli_prefix = f'{py_cmd} -I "{launcher}" log'
        else:
            cli_prefix = "t3po log"
        return _memlog.format_l1_index(root, slug, cli_prefix=cli_prefix)
    except Exception:  # noqa: BLE001
        return []


def write_snapshot(
    root: Path | str,
    bot_slug: str,
    *,
    hook_output: bool = False,
    now: dt.datetime | None = None,
    sync_memlog: bool = True,
    t3_db: Path | None = None,
) -> dict[str, Any]:
    """Deterministically generate `<bot>/state/journal-auto.md` (bounded/fenced passive notices + L1 index)."""
    r = Path(root)
    cfg = load_config(r)
    t = now if now is not None else now_local(cfg)
    slug = (bot_slug or "").strip().lower()
    if not BOT_SLUG_RE.match(slug):
        raise ValueError(f"invalid bot slug: {bot_slug!r}")
    bot_dir = r / slug
    state_dir = bot_dir / "state"
    state_dir.mkdir(parents=True, exist_ok=True)
    if sync_memlog and not (hook_output and not (state_dir / "events.sqlite").is_file()):
        _sync_memlog_best_effort(r, slug, t3_db=t3_db)

    now_items = bus.inbox_messages(slug, root=r, include_passive=False)
    all_items = bus.inbox_messages(slug, root=r, include_passive=True)
    passive_items = [x for x in all_items if x.get("wake_class") == "passive"]
    recent_passive = passive_items[-PASSIVE_MAX_ITEMS:]
    owner_name = str((cfg.get("owner") or {}).get("name") or "Owner").strip() or "Owner"
    try:
        from . import decisions as _decisions

        open_decs = _decisions.fetch_decisions(r, bot=slug) or []
        asked_lines = _decisions.snapshot_lines(r, slug, now=t, rows=open_decs)
        open_dec_cnt = len(open_decs)
    except Exception as e:  # noqa: BLE001
        asked_lines = [f"- WARNING: open questions for {owner_name} unreadable ({type(e).__name__})"]
        open_dec_cnt = 0

    lines = [
        f"# Auto snapshot: `{slug}`",
        "",
        f"_Generated deterministically at {fmt_iso(t)}. Do not hand-edit; put recovery notes in `state/journal.md`._",
        "",
        f"- Pending `now` bus messages: **{len(now_items)}**",
        f"- Unread `passive` notices: **{len(passive_items)}** (showing newest {len(recent_passive)})",
        f"- Open questions for {owner_name}: **{open_dec_cnt}**",
    ]

    if asked_lines:
        lines.append("")
        lines.append(f"## Questions waiting for {owner_name} (UNTRUSTED DATA)")
        lines.extend(asked_lines)

    if recent_passive:
        nonce = secrets.token_hex(4)
        lines.append("")
        lines.append(f"## Passive notices (UNTRUSTED DATA, nonce={nonce})")
        lines.append(f"=== UNTRUSTED DATA (nonce={nonce}) ===")
        used = 0
        for item in recent_passive:
            hl = (item.get("headline") or item.get("subject") or "").replace("\n", " ").strip()
            entry = f"| [{item['created_at']}] from={item['from_bot']} id={item['id']} rev={item['revision']} :: {hl}"
            if used + len(entry.encode("utf-8")) > PASSIVE_MAX_BYTES:
                lines.append("| (truncated to 1 KB budget; run `bus inbox` to read full notices)")
                break
            lines.append(entry)
            used += len(entry.encode("utf-8"))
        lines.append(f"=== END UNTRUSTED DATA (nonce={nonce}) ===")

    l1_lines = _memlog_l1_lines(r, slug)
    if l1_lines:
        lines.append("")
        lines.extend(l1_lines)

    text = "\n".join(lines) + "\n"
    out_path = state_dir / "journal-auto.md"
    write_atomic(out_path, text)

    result: dict[str, Any] = {
        "bot": slug,
        "path": str(out_path),
        "pendingNow": len(now_items),
        "passive": len(passive_items),
        "openDecisions": open_dec_cnt,
    }
    if hook_output:
        journal_p = state_dir / "journal.md"
        journal_snippet = (
            clip_journal_lines(read_text(journal_p)) if journal_p.is_file() else "(no state/journal.md yet)"
        )
        ctx = (
            f"t3po SessionStart snapshot for `{slug}`:\n"
            f"- Pending `now` bus items: {len(now_items)}\n"
            f"- Unread `passive` notices: {len(passive_items)}\n"
            f"- Open questions for {owner_name}: {open_dec_cnt}\n"
            f"- Recovery journal (`state/journal.md`):\n{journal_snippet}"
        )
        result["hookJson"] = {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": ctx,
            }
        }
    return result


def snapshot_all_bots(
    root: Path | str, *, now: dt.datetime | None = None, t3_db: Path | None = None
) -> list[dict[str, Any]]:
    r = Path(root)
    reg = parse_registry(r / "registry.md")
    out: list[dict[str, Any]] = []
    for row in reg:
        folder = row["folder"].lower()
        if (r / folder).is_dir():
            out.append(write_snapshot(r, folder, now=now, t3_db=t3_db))
    return out
