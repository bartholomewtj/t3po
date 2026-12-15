"""Shared test fixtures for t3po tests (isolated temp workspaces + synthetic T3 statev2.sqlite)."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


T3_FIXTURE_SCHEMA = """
CREATE TABLE orchestration_v2_projection_threads (
    thread_id TEXT PRIMARY KEY,
    project_id TEXT,
    title TEXT,
    provider_instance_id TEXT,
    updated_at TEXT,
    archived_at TEXT,
    deleted_at TEXT,
    payload_json TEXT
);
CREATE TABLE orchestration_v2_projection_thread_item_counts (
    thread_id TEXT PRIMARY KEY,
    item_count INTEGER
);
CREATE TABLE orchestration_v2_projection_runs (
    run_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    ordinal INTEGER NOT NULL,
    status TEXT NOT NULL,
    requested_at TEXT,
    completed_at TEXT
);
CREATE TABLE orchestration_v2_projection_messages (
    message_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    run_id TEXT,
    role TEXT NOT NULL,
    created_at TEXT NOT NULL,
    payload_json TEXT
);
CREATE TABLE orchestration_v2_projection_runtime_requests (
    runtime_request_id TEXT PRIMARY KEY,
    thread_id TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE scheduled_tasks (
    task_id TEXT PRIMARY KEY,
    title TEXT,
    prompt TEXT,
    enabled INTEGER DEFAULT 1,
    schedule_json TEXT,
    project_id TEXT,
    thread_id TEXT,
    next_run_at TEXT,
    last_run_at TEXT,
    last_run_status TEXT,
    last_run_error TEXT,
    run_count INTEGER DEFAULT 0,
    thread_mode TEXT
);
CREATE TABLE scheduled_task_webhook_pending (
    delivery_id TEXT PRIMARY KEY,
    task_id TEXT,
    coalesce_key TEXT,
    due_at TEXT,
    state TEXT
);
"""


def create_fixture_t3_db(
    db_path: Path,
    *,
    threads: list[dict[str, Any]] | None = None,
    runs: list[dict[str, Any]] | None = None,
    messages: list[dict[str, Any]] | None = None,
    requests: list[dict[str, Any]] | None = None,
    tasks: list[dict[str, Any]] | None = None,
    pending_webhooks: list[dict[str, Any]] | None = None,
    workflow_runs: list[dict[str, Any]] | None = None,
    workflow_steps: list[dict[str, Any]] | None = None,
    workflow_waits: list[dict[str, Any]] | None = None,
) -> Path:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(T3_FIXTURE_SCHEMA)
        for th in threads or []:
            payload = th.get("payload") or {}
            conn.execute(
                """INSERT INTO orchestration_v2_projection_threads
                   (thread_id, project_id, title, provider_instance_id, updated_at, archived_at, deleted_at, payload_json)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    th["thread_id"],
                    th.get("project_id", "proj-1"),
                    th.get("title", "Thread"),
                    th.get("provider", "claudeAgent"),
                    th.get("updated_at", "2026-06-01T08:00:00Z"),
                    th.get("archived_at"),
                    th.get("deleted_at"),
                    json.dumps(payload),
                ),
            )
            conn.execute(
                "INSERT INTO orchestration_v2_projection_thread_item_counts (thread_id, item_count) VALUES (?,?)",
                (th["thread_id"], int(th.get("item_count", 4))),
            )
        for run in runs or []:
            conn.execute(
                """INSERT INTO orchestration_v2_projection_runs
                   (run_id, thread_id, ordinal, status, requested_at, completed_at)
                   VALUES (?,?,?,?,?,?)""",
                (
                    run["run_id"],
                    run["thread_id"],
                    int(run.get("ordinal", 1)),
                    run.get("status", "completed"),
                    run.get("requested_at", "2026-06-01T08:00:00Z"),
                    run.get("completed_at", "2026-06-01T08:02:00Z"),
                ),
            )
        for msg in messages or []:
            conn.execute(
                """INSERT INTO orchestration_v2_projection_messages
                   (message_id, thread_id, run_id, role, created_at, payload_json)
                   VALUES (?,?,?,?,?,?)""",
                (
                    msg["message_id"],
                    msg["thread_id"],
                    msg.get("run_id"),
                    msg.get("role", "assistant"),
                    msg["created_at"],
                    json.dumps(msg.get("payload") or {"text": msg.get("text", "")}),
                ),
            )
        for req in requests or []:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runtime_requests (runtime_request_id, thread_id, status) VALUES (?,?,?)",
                (req["id"], req["thread_id"], req.get("status", "pending")),
            )
        for task in tasks or []:
            conn.execute(
                """INSERT INTO scheduled_tasks
                   (task_id, title, prompt, enabled, schedule_json, project_id, thread_id,
                    last_run_at, last_run_status, last_run_error, run_count, thread_mode)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    task["task_id"],
                    task.get("title", "Task"),
                    task.get("prompt", ""),
                    1 if task.get("enabled", True) else 0,
                    json.dumps(task.get("schedule") or {"type": "webhook"}),
                    task.get("project_id", "proj-1"),
                    task.get("thread_id", ""),
                    task.get("last_run_at"),
                    task.get("last_run_status", "completed"),
                    task.get("last_run_error"),
                    int(task.get("run_count", 1)),
                    task.get("thread_mode", "fresh_session"),
                ),
            )
        for pw in pending_webhooks or []:
            conn.execute(
                "INSERT INTO scheduled_task_webhook_pending (delivery_id, task_id, coalesce_key, due_at, state) VALUES (?,?,?,?,?)",
                (
                    pw["delivery_id"],
                    pw.get("task_id"),
                    pw.get("coalesce_key"),
                    pw.get("due_at"),
                    pw.get("state", "pending"),
                ),
            )
        if workflow_runs is not None or workflow_steps is not None or workflow_waits is not None:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS workflow_runs (
                    run_id TEXT PRIMARY KEY,
                    workflow TEXT NOT NULL,
                    version INTEGER DEFAULT 1,
                    title TEXT,
                    status TEXT NOT NULL,
                    detail TEXT,
                    pauses INTEGER DEFAULT 0,
                    held INTEGER DEFAULT 0,
                    started_at TEXT,
                    updated_at TEXT,
                    ended_at TEXT,
                    tags_json TEXT DEFAULT '[]',
                    subject_url TEXT
                );
                CREATE TABLE IF NOT EXISTS workflow_steps (
                    run_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    kind TEXT,
                    status TEXT NOT NULL,
                    thread_id TEXT,
                    started_at TEXT,
                    PRIMARY KEY (run_id, name)
                );
                CREATE TABLE IF NOT EXISTS workflow_waits (
                    run_id TEXT NOT NULL,
                    name TEXT NOT NULL,
                    workflow TEXT NOT NULL,
                    token TEXT,
                    request_json TEXT,
                    deadline TEXT,
                    opened_at TEXT,
                    signalled_at TEXT,
                    PRIMARY KEY (run_id, name)
                );
                """
            )
            for wr in workflow_runs or []:
                conn.execute(
                    """INSERT INTO workflow_runs
                       (run_id, workflow, version, title, status, detail, pauses, held, started_at, updated_at, ended_at, tags_json, subject_url)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        wr["run_id"],
                        wr["workflow"],
                        int(wr.get("version", 1)),
                        wr.get("title") or wr["workflow"],
                        wr.get("status", "completed"),
                        wr.get("detail") or "",
                        int(wr.get("pauses", 0)),
                        1 if wr.get("held") else 0,
                        wr.get("started_at", "2026-06-01T08:00:00Z"),
                        wr.get("updated_at", "2026-06-01T08:01:00Z"),
                        wr.get("ended_at"),
                        json.dumps(wr.get("tags") or []),
                        wr.get("subject_url"),
                    ),
                )
            for ws in workflow_steps or []:
                conn.execute(
                    "INSERT INTO workflow_steps (run_id, name, kind, status, thread_id, started_at) VALUES (?,?,?,?,?,?)",
                    (
                        ws["run_id"],
                        ws["name"],
                        ws.get("kind", "agent"),
                        ws.get("status", "running"),
                        ws.get("thread_id"),
                        ws.get("started_at", "2026-06-01T08:00:00Z"),
                    ),
                )
            for ww in workflow_waits or []:
                conn.execute(
                    """INSERT INTO workflow_waits
                       (run_id, name, workflow, token, request_json, deadline, opened_at, signalled_at)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (
                        ww["run_id"],
                        ww["name"],
                        ww["workflow"],
                        ww.get("token", "SECRET-WAIT-TOKEN"),
                        json.dumps(ww["request"]) if isinstance(ww.get("request"), dict) else ww.get("request_json"),
                        ww.get("deadline"),
                        ww.get("opened_at", "2026-06-01T08:00:00Z"),
                        ww.get("signalled_at"),
                    ),
                )
        conn.commit()
    finally:
        conn.close()
    return db_path
