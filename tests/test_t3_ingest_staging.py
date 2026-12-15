"""Characterization tests for `memlog.t3_ingest._stage_t3_history` across every T3 projection table."""

from __future__ import annotations

import json
import sqlite3
import unittest
from typing import Any

import _helpers  # noqa: F401  (puts src/ on sys.path)
from t3po.memlog.t3_ingest import _stage_t3_history

SCHEMA = """
CREATE TABLE orchestration_v2_projection_messages (
    message_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, role TEXT,
    created_at TEXT, updated_at TEXT, streaming INTEGER, payload_json TEXT
);
CREATE TABLE orchestration_v2_projection_runs (
    run_id TEXT PRIMARY KEY, thread_id TEXT, ordinal INTEGER, status TEXT,
    provider_instance_id TEXT, requested_at TEXT, completed_at TEXT
);
CREATE TABLE orchestration_v2_projection_turn_items (
    turn_item_id TEXT PRIMARY KEY, thread_id TEXT, run_id TEXT, ordinal INTEGER,
    type TEXT, status TEXT, updated_at TEXT, payload_json TEXT
);
CREATE TABLE orchestration_v2_projection_runtime_requests (
    runtime_request_id TEXT PRIMARY KEY, thread_id TEXT, kind TEXT, status TEXT,
    created_at TEXT, resolved_at TEXT, payload_json TEXT
);
"""

TID_MAP = {"th-1": "notes"}
RUN2_ROW = ("run-2", "notes", "th-1", 2, "running", "", "2026-06-01T09:00:00.000Z", "", "agent", "start job")


def _db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    msgs = [
        ("m0", "run-2", "user", "2026-06-01T07:00:00Z", {"text": "start job", "createdBy": "agent"}),
        ("m1", "run-1", "user", "2026-06-01T08:00:00Z", {"text": "hi", "createdBy": "user", "creationSource": "web"}),
        ("m2", "run-1", "assistant", "2026-06-01T08:01:00Z", {"content": [{"text": "hello"}, "back"]}),
        ("m3", "run-1", "user", "2026-06-01T08:02:00Z", {"text": "W-WAKE ping", "createdBy": "agent"}),
        ("m4", "run-2", "assistant", "2026-06-01T08:03:00Z", "not json"),
    ]
    for mid, rid, role, ts, payload in msgs:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?,?,?)",
            (mid, "th-1", rid, role, ts, ts, 0, payload if isinstance(payload, str) else json.dumps(payload)),
        )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
        ("run-1", "th-1", 1, "completed", "claudeAgent", "2026-06-01T08:00:00Z", "2026-06-01T08:05:00Z"),
    )
    conn.execute(
        "INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?,?)",
        ("run-2", "th-1", 2, "running", None, "2026-06-01T09:00:00Z", None),
    )
    items: list[tuple[str, str, str, dict[str, Any]]] = [
        ("i1", "command_execution", "completed", {"command": "ls -la", "output": "a\nb", "exitCode": 0}),
        ("i2", "dynamic_tool", "completed", {"toolName": "Read", "title": "Read cfg", "input": {"path": "x"}}),
        ("i3", "dynamic_tool", "failed", {"toolName": "Grep", "input": "pat", "error": {"msg": "bad"}}),
        ("i4", "file_change", "completed", {"title": "Edit", "id": "skip", "changes": [1, 2]}),
        (
            "i5",
            "user_input_request",
            "completed",
            {
                "requestId": "req-1",
                "questions": [
                    {"id": "q1", "question": "Ship?", "options": [{"label": "Yes", "value": "y"}, {"label": "No"}]}
                ],
                "answers": {"q1": "y"},
            },
        ),
        ("i6", "reasoning", "completed", {"text": "hidden"}),
    ]
    for n, (iid, itype, status, payload) in enumerate(items):
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?)",
            (iid, "th-1", "run-1", n, itype, status, f"2026-06-01T08:1{n}:00Z", json.dumps(payload)),
        )
    reqs = [
        ("req-1", "user_input", "resolved", "2026-06-01T08:20:00Z", None, {}),
        ("req-2", "user_input", "pending", "2026-06-01T08:21:00Z", None, {"questions": [{"question": "Why?"}]}),
        ("req-3", "command", "resolved", "2026-06-01T08:22:00Z", "2026-06-01T08:23:00Z", {"decision": "accept"}),
    ]
    for rid, kind, status, created, resolved, payload in reqs:
        conn.execute(
            "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,?,?,?,?)",
            (rid, "th-1", kind, status, created, resolved, json.dumps(payload)),
        )
    return conn


class StageT3HistoryTests(unittest.TestCase):
    def test_full_stage_from_empty_meta(self) -> None:
        conn = _db()
        events, runs, meta = _stage_t3_history(conn, TID_MAP, {})
        ids = [e[0] for e in events]
        self.assertEqual(
            ids,
            [
                "t3msg:m0",
                "t3msg:m1",
                "t3msg:m2",
                "t3msg:m3",
                "t3item:i1",
                "t3item:i2",
                "t3item:i3",
                "t3item:i4",
                "t3req:req-1",
                "t3req:req-2",
                "t3req:req-3",
            ],
        )
        by_id = {e[0]: e for e in events}
        self.assertEqual(by_id["t3msg:m1"][3], "owner_message")
        self.assertEqual(by_id["t3msg:m1"][7], "owner")
        self.assertEqual(by_id["t3msg:m2"][9], "hello\nback")
        self.assertEqual((by_id["t3msg:m3"][3], by_id["t3msg:m3"][7]), ("user_message", "agent"))

        cmd = by_id["t3item:i1"]
        self.assertEqual(cmd[8], "$ ls -la (exit=0)")
        self.assertEqual(cmd[9], "Command: ls -la\nExit: 0\n\na\nb")
        self.assertEqual(json.loads(cmd[10]), {"status": "completed", "exitCode": 0})

        read = by_id["t3item:i2"]
        self.assertEqual(read[8], "Read cfg")
        self.assertEqual(read[9], 'Read: Read cfg\ninput: {"path": "x"}')
        self.assertEqual(json.loads(read[10]), {"toolName": "Read", "status": "completed"})

        grep = by_id["t3item:i3"]
        self.assertEqual(grep[9], 'Tool: Grep\nStatus: failed\nInput: pat\nOutput: {"msg": "bad"}')

        other = by_id["t3item:i4"]
        self.assertEqual((other[3], other[8]), ("file_change", "Edit"))
        self.assertEqual(json.loads(other[9]), {"title": "Edit", "changes": [1, 2]})

        # The turn-item request wins; the duplicate runtime request row is skipped.
        req1 = by_id["t3req:req-1"]
        self.assertEqual((req1[2], req1[3], req1[8]), ("t3_request", "user_input_request", "Q: Ship? -> A: Yes"))
        self.assertEqual(json.loads(req1[10])["origin"], "turn_item")
        self.assertEqual(sum(1 for i in ids if i == "t3req:req-1"), 1)

        req2 = by_id["t3req:req-2"]
        self.assertEqual((req2[2], req2[8], req2[9]), ("t3_request", "Q: Why? (unanswered)", "Why?"))
        self.assertIsNone(req2[6])

        req3 = by_id["t3req:req-3"]
        self.assertEqual((req3[2], req3[3], req3[8]), ("t3_tool", "command", "approval:command (accept)"))
        self.assertEqual(json.loads(req3[9]), {"decision": "accept", "status": "resolved"})
        self.assertEqual(req3[4], "2026-06-01T08:23:00.000Z")

        self.assertEqual(
            runs,
            [
                (
                    "run-1",
                    "notes",
                    "th-1",
                    1,
                    "completed",
                    "claudeAgent",
                    "2026-06-01T08:00:00.000Z",
                    "2026-06-01T08:05:00.000Z",
                    "owner",
                    "hi -> hello back",
                ),
                RUN2_ROW,
            ],
        )
        self.assertEqual(
            sorted(meta),
            ["t3_item_wm", "t3_msg_wm", "t3_req_wm", "t3_run_wm", "t3_threads_sig"],
        )
        self.assertEqual(meta["t3_msg_wm"], "2026-06-01T08:03:00.000Z")
        self.assertEqual(meta["t3_item_wm"], "2026-06-01T08:14:00.000Z")
        self.assertEqual(meta["t3_req_wm"], "2026-06-01T08:23:00.000Z")

    def test_incremental_stage_backfills_run_summary_and_keeps_active_runs(self) -> None:
        conn = _db()
        _, _, meta = _stage_t3_history(conn, TID_MAP, {})
        events, runs, meta2 = _stage_t3_history(conn, TID_MAP, meta)
        # Watermarks are floored, so recent rows are re-read; ids stay stable for idempotent inserts.
        self.assertEqual(
            [e[0] for e in events],
            ["t3msg:m2", "t3msg:m3", "t3item:i3", "t3item:i4", "t3req:req-1", "t3req:req-2", "t3req:req-3"],
        )
        # Only the still-running run is re-read; its first user message (behind the message watermark)
        # is backfilled so the trigger and summary match the full stage.
        self.assertEqual(runs, [RUN2_ROW])
        self.assertEqual(meta2, meta)

    def test_empty_thread_map_stages_nothing(self) -> None:
        self.assertEqual(_stage_t3_history(_db(), {}, {"t3_msg_wm": "x"}), ([], [], {}))


if __name__ == "__main__":
    unittest.main()
