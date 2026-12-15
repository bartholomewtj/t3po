"""Unit and subprocess tests for L0/L1/L2 memory upgrades in t3po:
- memlog (per-bot isolated events.sqlite, FTS5 search, read, strictly read-only SQL authorizer,
  CWD isolation, secret redaction, thread lineage, untrusted fencing, L1 index)
- bus (append-only probe_runs + messages_fts backfill/search)
- botd (journal.md head+tail hook clipping + deterministic L1 index in journal-auto.md)
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers import REPO_ROOT, create_fixture_t3_db
from t3po import botd, bus, memlog, scaffold
from t3po.config import load_config, save_config

UTC = dt.timezone.utc

EXTRA_T3_TABLES = """
CREATE TABLE IF NOT EXISTS orchestration_v2_projection_turn_items (
    turn_item_id TEXT PRIMARY KEY,
    thread_id TEXT,
    run_id TEXT,
    node_id TEXT,
    provider_thread_id TEXT,
    provider_turn_id TEXT,
    parent_item_id TEXT,
    ordinal INTEGER,
    type TEXT,
    status TEXT,
    updated_at TEXT,
    payload_json TEXT,
    inline_work_output TEXT
);
"""


def _upgrade_t3_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(EXTRA_T3_TABLES)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(orchestration_v2_projection_runtime_requests)")}
    if "payload_json" not in cols:
        conn.execute("DROP TABLE orchestration_v2_projection_runtime_requests")
        conn.execute(
            """CREATE TABLE orchestration_v2_projection_runtime_requests (
                   runtime_request_id TEXT PRIMARY KEY,
                   thread_id TEXT,
                   kind TEXT,
                   status TEXT,
                   created_at TEXT,
                   resolved_at TEXT,
                   payload_json TEXT
               )"""
        )
    conn.commit()
    conn.close()


class T3poMemlogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-memlog-test-")
        self.root = Path(self.tmp.name) / "ws"
        self.t3_db = Path(self.tmp.name) / "statev2.sqlite"
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="UTC",
            t3_db_path=str(self.t3_db),
            t3_env_id="env-test",
        )
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails", email_address="alex@example.com")
        scaffold.add_bot(self.root, slug="scout", name="Scout", blueprint="custom", role="Monitor feeds")
        scaffold.wire_bot(self.root, slug="router", project_id="proj-r", thread_id="th-router")
        scaffold.wire_bot(self.root, slug="emails", project_id="proj-e", thread_id="th-emails")
        scaffold.wire_bot(self.root, slug="scout", project_id="proj-s", thread_id="th-scout")

        cfg = load_config(self.root)
        cfg["bots"]["scout"]["previous_thread_ids"] = ["th-scout-v1"]
        save_config(self.root, cfg)

        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
                {"thread_id": "th-scout", "project_id": "proj-s", "title": "Scout"},
                {"thread_id": "th-scout-v1", "project_id": "proj-s", "title": "Scout v1"},
                {"thread_id": "th-personal", "project_id": "proj-priv", "title": "Personal Notes"},
            ],
            runs=[
                {
                    "run_id": "r-s0",
                    "thread_id": "th-scout-v1",
                    "status": "completed",
                    "requested_at": "2026-05-25T08:00:00Z",
                    "completed_at": "2026-05-25T08:01:00Z",
                },
                {
                    "run_id": "r-s1",
                    "thread_id": "th-scout",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:00:00Z",
                    "completed_at": "2026-06-01T08:01:00Z",
                },
                {
                    "run_id": "r-e1",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:02:00Z",
                    "completed_at": "2026-06-01T08:03:00Z",
                },
                {
                    "run_id": "r-p1",
                    "thread_id": "th-personal",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:04:00Z",
                    "completed_at": "2026-06-01T08:05:00Z",
                },
            ],
            messages=[
                {
                    "message_id": "m-s0",
                    "thread_id": "th-scout-v1",
                    "run_id": "r-s0",
                    "role": "assistant",
                    "created_at": "2026-05-25T08:01:00Z",
                    "text": "Archived v1 release notes tracked successfully.",
                },
                {
                    "message_id": "m-s1u",
                    "thread_id": "th-scout",
                    "run_id": "r-s1",
                    "role": "user",
                    "created_at": "2026-06-01T08:00:10Z",
                    "payload": {"text": "Check build-pipeline-42 status", "createdBy": "user", "creationSource": "web"},
                },
                {
                    "message_id": "m-s1a",
                    "thread_id": "th-scout",
                    "run_id": "r-s1",
                    "role": "assistant",
                    "created_at": "2026-06-01T08:01:00Z",
                    "text": "Build green; avoid leaking sk-ant-abcdefghijklmnopqrstuvwx or https://relay.example.test/webhooks/secretvalue1234567890.",
                },
                {
                    "message_id": "m-e1",
                    "thread_id": "th-emails",
                    "run_id": "r-e1",
                    "role": "assistant",
                    "created_at": "2026-06-01T08:03:00Z",
                    "text": "PRIVATE_EMAIL_ONLY_FACT_ALPHA",
                },
                {
                    "message_id": "m-p1",
                    "thread_id": "th-personal",
                    "run_id": "r-p1",
                    "role": "assistant",
                    "created_at": "2026-06-01T08:05:00Z",
                    "text": "STRICTLY_NON_BOT_PERSONAL_SECRET",
                },
            ],
        )
        _upgrade_t3_db(self.t3_db)
        conn = sqlite3.connect(self.t3_db)
        conn.execute(
            "INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "ti-card-1",
                "th-scout",
                "r-s1",
                "n1",
                "pt1",
                "pturn1",
                None,
                1,
                "user_input_request",
                "completed",
                "2026-06-01T08:00:40Z",
                json.dumps(
                    {
                        "requestId": "req-scout-1",
                        "status": "completed",
                        "questions": [
                            {
                                "id": "q1",
                                "question": "Track beta releases?",
                                "options": [
                                    {"label": "Stable only (Recommended)", "value": "1"},
                                    {"label": "Include betas", "value": "2"},
                                ],
                            }
                        ],
                        "questionAnswer": {"answers": {"q1": ["1"]}},
                    }
                ),
                None,
            ),
        )
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_journal_head_tail_clipping_in_session_start_hook(self) -> None:
        lines = ["# Router journal", "", "## State", "- Top header context"]
        for i in range(1, 70):
            lines.append(f"- Line {i}: {'STALE_EARLY' if i < 55 else 'FRESH_LATEST'} entry {i}")
        (self.root / "router" / "state" / "journal.md").write_text("\n".join(lines) + "\n", encoding="utf-8")

        res = botd.write_snapshot(self.root, "router", hook_output=True, t3_db=self.t3_db)
        ctx = res["hookJson"]["hookSpecificOutput"]["additionalContext"]
        self.assertIn("# Router journal", ctx)
        self.assertIn("Top header context", ctx)
        self.assertIn("FRESH_LATEST entry 69", ctx)
        self.assertIn("middle line(s) omitted", ctx)

    def test_probe_runs_append_only_and_bus_fts5(self) -> None:
        t1 = dt.datetime(2026, 6, 1, 8, 0, tzinfo=UTC)
        t2 = dt.datetime(2026, 6, 2, 8, 0, tzinfo=UTC)
        bus.probe_commit(
            probe_id="feed-check",
            bot="scout",
            expected_cadence_min=1440,
            status="ok",
            summary="10 feeds ok",
            baseline={"feeds": 10},
            now=t1,
            root=self.root,
        )
        bus.probe_commit(
            probe_id="feed-check",
            bot="scout",
            expected_cadence_min=1440,
            status="warn",
            summary="1 feed slow",
            baseline={"feeds": 11},
            now=t2,
            root=self.root,
        )
        c = bus.connect(bus.db_path(self.root), readonly=True)
        assert c is not None
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM probe_state WHERE probe_id='feed-check'").fetchone()[0], 1)
            rows = c.execute(
                "SELECT status, metrics_json FROM probe_runs WHERE probe_id='feed-check' ORDER BY ran_at ASC"
            ).fetchall()
            self.assertEqual(len(rows), 2)
            self.assertEqual(json.loads(rows[0]["metrics_json"])["feeds"], 10)
            self.assertEqual(json.loads(rows[1]["metrics_json"])["feeds"], 11)
        finally:
            c.close()

        bus.send_message(
            from_bot="scout",
            to_bot="router",
            slug="update",
            kind="fyi",
            subject="Release radar",
            headline="New LTS build",
            body="Upstream published LTS 4.2.",
            now=t2,
            root=self.root,
            refresh_snapshot=False,
        )
        c = bus.connect(bus.db_path(self.root), readonly=True)
        assert c is not None
        try:
            hits = c.execute(
                "SELECT m.id FROM messages_fts f JOIN messages m ON m.rowid = f.rowid WHERE messages_fts MATCH '\"Upstream\"'"
            ).fetchall()
            self.assertEqual(len(hits), 1)
        finally:
            c.close()

    def test_sync_isolation_redaction_search_sql_and_l1_index(self) -> None:
        t = dt.datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="priv",
            kind="fyi",
            subject="PRIVATE_EMAIL_BUS_ONLY",
            body="Invoice details",
            now=t,
            root=self.root,
            refresh_snapshot=False,
        )
        bus.probe_commit(
            probe_id="scout-p",
            bot="scout",
            expected_cadence_min=1440,
            status="ok",
            summary="All feeds green",
            baseline={"ok": 5},
            now=t,
            root=self.root,
        )
        (self.root / "scout" / "state" / "memory-archive.md").write_text(
            "# Archive\n- (2026-05-20) Historical webhook cadence note.\n", encoding="utf-8"
        )
        (self.root / "shared" / "decisions-log.md").write_text(
            "# Decisions\n| Decision | Answer | When |\n|---|---|---|\n| Scout cadence | Daily 09:00 | 2026-05-28 09:00 |\n",
            encoding="utf-8",
        )

        memlog.sync_all(self.root, t3_db=self.t3_db)

        # Scout finds v1 thread, hyphenated query, resolved card label, probe run, archive note
        self.assertEqual(memlog.search_events(self.root, "scout", "Archived v1")["count"], 1)
        self.assertEqual(memlog.search_events(self.root, "scout", "build-pipeline-42")["count"], 1)
        self.assertEqual(memlog.search_events(self.root, "scout", "Stable only")["count"], 1)
        self.assertEqual(memlog.search_events(self.root, "scout", "All feeds green", source="probe_run")["count"], 1)
        self.assertEqual(memlog.search_events(self.root, "scout", "webhook cadence")["count"], 1)

        # Secrets redacted
        self.assertEqual(memlog.search_events(self.root, "scout", "abcdefghijklmnopqrstuvwx")["count"], 0)
        self.assertEqual(memlog.search_events(self.root, "scout", "secretvalue1234567890")["count"], 0)

        # Strict isolation: scout cannot see emails or personal; router sees fleet + decisions, never personal
        self.assertEqual(memlog.search_events(self.root, "scout", "PRIVATE_EMAIL_ONLY_FACT_ALPHA")["count"], 0)
        self.assertEqual(memlog.search_events(self.root, "scout", "PRIVATE_EMAIL_BUS_ONLY")["count"], 0)
        self.assertEqual(memlog.search_events(self.root, "scout", "STRICTLY_NON_BOT_PERSONAL_SECRET")["count"], 0)
        self.assertGreaterEqual(memlog.search_events(self.root, "router", "PRIVATE_EMAIL_ONLY_FACT_ALPHA")["count"], 1)
        self.assertGreaterEqual(memlog.search_events(self.root, "router", "Daily 09:00", source="decision")["count"], 1)
        self.assertEqual(memlog.search_events(self.root, "router", "STRICTLY_NON_BOT_PERSONAL_SECRET")["count"], 0)

        # Read-only SQL authorizer
        q_ok = memlog.query_events(self.root, "scout", "SELECT COUNT(*) AS n FROM events")
        self.assertGreaterEqual(q_ok["rows"][0]["n"], 4)
        for bad in (
            "DELETE FROM events",
            "DROP TABLE events",
            "PRAGMA journal_mode=DELETE",
            f"ATTACH DATABASE '{self.t3_db.as_posix()}' AS ext",
            "VACUUM",
            "SELECT 1; DROP TABLE events",
        ):
            with self.subTest(sql=bad):
                with self.assertRaises(memlog.MemlogError) as ctx:
                    memlog.query_events(self.root, "scout", bad)
                self.assertEqual(ctx.exception.exit_code, memlog.SQL_DENIED)

        # Snapshot includes bounded L1 index
        snap_res = botd.write_snapshot(self.root, "scout", t3_db=self.t3_db)
        snap_txt = Path(snap_res["path"]).read_text(encoding="utf-8")
        self.assertIn("## History index (L1", snap_txt)
        self.assertIn("=== UNTRUSTED LOG INDEX [nonce=", snap_txt)
        self.assertIn("Track beta releases?", snap_txt)

    def test_cli_log_subcommands_and_cwd_guard(self) -> None:
        cli_entry = str(REPO_ROOT / "t3po_cli.py")
        r_sync = subprocess.run(
            [
                sys.executable,
                "-I",
                cli_entry,
                "log",
                "sync",
                "--all",
                "--root",
                str(self.root),
                "--t3-db",
                str(self.t3_db),
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_sync.returncode, 0, r_sync.stderr)

        # Worker scout cwd cannot describe emails
        r_deny = subprocess.run(
            [sys.executable, "-I", cli_entry, "log", "describe", "--bot", "emails", "--root", str(self.root)],
            cwd=str(self.root / "scout"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_deny.returncode, memlog.BAD_INPUT)

        # Worker scout cwd can search & query its own log
        r_ok = subprocess.run(
            [sys.executable, "-I", cli_entry, "log", "search", "Stable only", "--root", str(self.root)],
            cwd=str(self.root / "scout"),
            capture_output=True,
            text=True,
        )
        self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
        self.assertIn("=== UNTRUSTED LOG DATA [nonce=", r_ok.stdout)
        self.assertIn("Stable only", r_ok.stdout)

    def test_worker_lineage_json_ignored_and_cross_bot_excluded(self) -> None:
        # Malicious worker writes thread-lineage.json trying to claim personal & emails threads.
        (self.root / "scout" / "state" / "thread-lineage.json").write_text(
            json.dumps({"thread_ids": ["th-personal", "th-emails"]}), encoding="utf-8"
        )
        # Even a misconfigured previous_thread_ids referencing another bot's active thread must be excluded.
        cfg = load_config(self.root)
        cfg["bots"]["scout"]["previous_thread_ids"] = ["th-scout-v1", "th-emails"]
        save_config(self.root, cfg)

        memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)
        self.assertEqual(memlog.search_events(self.root, "scout", "STRICTLY_NON_BOT_PERSONAL_SECRET")["count"], 0)
        self.assertEqual(memlog.search_events(self.root, "scout", "PRIVATE_EMAIL_ONLY_FACT_ALPHA")["count"], 0)
        self.assertEqual(memlog.search_events(self.root, "scout", "Archived v1")["count"], 1)

    def test_atomic_bus_v1_to_v2_upgrade_and_narrow_fts_trigger(self) -> None:
        db = bus.db_path(self.root)
        db.parent.mkdir(parents=True, exist_ok=True)
        if db.is_file():
            db.unlink()
        c0 = sqlite3.connect(db)
        for stmt in bus.SCHEMA_STMTS:
            if "probe_runs" not in stmt:
                c0.execute(stmt)
        c0.execute(
            """INSERT INTO messages (
                   id, created_at, from_bot, to_bot, kind, wake_class, priority,
                   subject, headline, body, status, revision, not_before
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "m-v1-1",
                "2026-06-01T08:00:00Z",
                "scout",
                "router",
                "fyi",
                "digest",
                "normal",
                "Legacy V1 Subject",
                "Legacy V1 Headline",
                "Legacy V1 BodyTokenZebra",
                "pending",
                1,
                "2026-06-01T08:00:00Z",
            ),
        )
        c0.commit()
        c0.close()

        c = bus.connect(db)
        assert c is not None
        try:
            self.assertEqual(c.execute("PRAGMA user_version").fetchone()[0], bus.BUS_SCHEMA_VERSION)
            self.assertIsNotNone(
                c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='decisions'").fetchone()
            )
            hits = c.execute(
                "SELECT m.id FROM messages_fts f JOIN messages m ON m.rowid = f.rowid WHERE messages_fts MATCH '\"BodyTokenZebra\"'"
            ).fetchall()
            self.assertEqual([r["id"] for r in hits], ["m-v1-1"])
            c.execute(
                "UPDATE messages SET status = 'acked', acked_at = ? WHERE id = ?", ("2026-06-01T09:00:00Z", "m-v1-1")
            )
            c.commit()
            c.execute("INSERT INTO messages_fts(messages_fts) VALUES('integrity-check')")
        finally:
            c.close()

    def test_incremental_sync_watermarks_and_cold_hook_guard(self) -> None:
        # init_workspace / add_bot must NOT pre-create events.sqlite (preserves cold SessionStart guard).
        ev_db = memlog.events_db_path(self.root, "scout")
        self.assertFalse(ev_db.is_file())
        botd.write_snapshot(self.root, "scout", hook_output=True, t3_db=self.t3_db)
        self.assertFalse(ev_db.is_file())

        # First sync populates events.sqlite with owner trigger & summary; second warm sync writes 0 rows.
        r1 = memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)
        self.assertGreaterEqual(r1["written"]["messages"], 2)
        q_run = memlog.query_events(self.root, "scout", "SELECT trigger, summary FROM runs WHERE run_id = 'r-s1'")
        self.assertEqual(q_run["rows"][0]["trigger"], "owner")
        self.assertIn("Check build-pipeline-42 status", q_run["rows"][0]["summary"])
        q_own = memlog.query_events(self.root, "scout", "SELECT event_type FROM events WHERE event_key = 't3msg:m-s1u'")
        self.assertEqual(q_own["rows"][0]["event_type"], "owner_message")

        r2 = memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)
        self.assertEqual(sum(r2["written"].values()), 0)
        self.assertEqual(r2["written"]["runs"], 0)

        # Adding a much later message (>120s past r-s1's initial message) must NOT clobber r-s1 trigger/summary on router or worker sync!
        memlog.sync_bot(self.root, "router", t3_db=self.t3_db)
        conn = sqlite3.connect(self.t3_db)
        try:
            conn.execute(
                """INSERT INTO orchestration_v2_projection_messages
                   (message_id, thread_id, run_id, role, created_at, payload_json)
                   VALUES (?,?,?,?,?,?)""",
                (
                    "m-s2",
                    "th-scout",
                    "r-s1",
                    "assistant",
                    "2026-06-01T08:15:00Z",
                    json.dumps({"text": "DeltaMessageOmega7"}),
                ),
            )
            conn.execute(
                """INSERT INTO orchestration_v2_projection_messages
                   (message_id, thread_id, run_id, role, created_at, payload_json)
                   VALUES (?,?,?,?,?,?)""",
                (
                    "m-e2",
                    "th-emails",
                    "r-e1",
                    "assistant",
                    "2026-06-01T08:16:00Z",
                    json.dumps({"text": "Later emails delta"}),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        r3 = memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)
        self.assertEqual(r3["written"]["messages"], 1)
        self.assertEqual(memlog.search_events(self.root, "scout", "DeltaMessageOmega7")["count"], 1)
        # Re-sync router twice so msg_wm advances past r-s1 while run_wm re-reads r-s1
        memlog.sync_bot(self.root, "router", t3_db=self.t3_db)
        memlog.sync_bot(self.root, "router", t3_db=self.t3_db)
        for bslug in ("scout", "router"):
            qr = memlog.query_events(self.root, bslug, "SELECT trigger, summary FROM runs WHERE run_id = 'r-s1'")
            self.assertEqual(qr["rows"][0]["trigger"], "owner")
            self.assertIn("Check build-pipeline-42 status", qr["rows"][0]["summary"])

    def test_premerge_regressions_archive_decisions_cwd_wire_and_redaction(self) -> None:
        # 1. Spaced GFM separator in shared/decisions-log.md is skipped (not ingested as "--- -> ---")
        (self.root / "shared" / "decisions-log.md").write_text(
            "# Decisions\n| Decision | Answer | When |\n| --- | --- | --- |\n| Real choice | Yes | 2026-06-01 09:00 |\n",
            encoding="utf-8",
        )
        # 2. Archived bus jsonl preserves full Headline / Approval / body / meta_json (doesn't strip live row)
        t_old = dt.datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
        m = bus.send_message(
            from_bot="router",
            to_bot="scout",
            slug="arch-keep",
            kind="reply",
            wake="passive",
            subject="Archive subject",
            headline="Rich headline",
            owner_approval="Alex approved in th-router",
            body="Full archived body",
            now=t_old,
            root=self.root,
            refresh_snapshot=False,
        )
        bus.ack_message(msg_id=m["id"], revision=1, bot="scout", reason="Done cleanly", now=t_old, root=self.root)
        memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)
        bus.archive_bus(days=30, apply=True, now=dt.datetime(2026, 6, 1, 9, 0, tzinfo=UTC), root=self.root)
        memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)
        q_arch = memlog.query_events(
            self.root, "scout", "SELECT body, meta_json FROM events WHERE source = 'bus' LIMIT 1"
        )
        self.assertIn("Rich headline", q_arch["rows"][0]["body"])
        self.assertIn("Alex approved in th-router", q_arch["rows"][0]["body"])
        self.assertIn("Done cleanly", q_arch["rows"][0]["body"])
        self.assertTrue(json.loads(q_arch["rows"][0]["meta_json"]).get("archived"))

        memlog.sync_bot(self.root, "router", t3_db=self.t3_db)
        q_dec = memlog.query_events(self.root, "router", "SELECT title FROM events WHERE source = 'decision'")
        self.assertEqual([r["title"] for r in q_dec["rows"]], ["Real choice -> Yes"])

        # 3. wire_bot preserves replaced thread_id in previous_thread_ids
        scaffold.wire_bot(self.root, slug="scout", thread_id="th-scout-v2")
        cfg2 = load_config(self.root)
        self.assertEqual(cfg2["bots"]["scout"]["thread_id"], "th-scout-v2")
        self.assertIn("th-scout", cfg2["bots"]["scout"]["previous_thread_ids"])

        # 4. Double-escaped JSON secrets are redacted & botd snapshot enforces worker CWD guard
        self.assertNotIn(
            "secretvalue1234567890abcdef",
            memlog.redact_secrets(r"{\"api_key\":\"secretvalue1234567890abcdef\"}"),
        )
        cli_entry = str(REPO_ROOT / "t3po_cli.py")
        r_snap_deny = subprocess.run(
            [
                sys.executable,
                "-I",
                cli_entry,
                "botd",
                "snapshot",
                "--bot",
                "emails",
                "--hook-output",
                "--root",
                str(self.root),
            ],
            cwd=str(self.root / "scout"),
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r_snap_deny.returncode, 0)

        # 5. L1 index uses zero-install workspace launcher path when bin/t3po.py exists
        snap_res = botd.write_snapshot(self.root, "scout", sync_memlog=False)
        snap_txt = Path(snap_res["path"]).read_text(encoding="utf-8")
        self.assertIn("bin", snap_txt)
        self.assertIn("t3po.py", snap_txt)

    def test_secret_redaction_json_trailing_hyphen_and_pre_clip(self) -> None:
        for raw, secret_sub in (
            ('{"api_key":"secretvalue1234567890abcdef"}', "secretvalue1234567890abcdef"),
            ('{"Authorization":"Basic dXNlcjpwYXNzMTIzNDU2Nzg5MA=="}', "dXNlcjpwYXNzMTIzNDU2Nzg5MA"),
            ("Google key AIzaSyB1234567890abcdefghijklmnop- trailing", "AIzaSyB1234567890"),
        ):
            red = memlog.redact_secrets(raw)
            self.assertNotIn(secret_sub, red)
            self.assertIn("[REDACTED", red)
        clipped = memlog._clip_line(("x" * 112) + " sk-ant-supersecretboundarytoken9876543210", 120)
        self.assertNotIn("sk-ant-super", clipped)

    def test_fts5_sql_query_row0_cap_and_groupby(self) -> None:
        conn = sqlite3.connect(self.t3_db)
        try:
            for i in range(60):
                conn.execute(
                    """INSERT INTO orchestration_v2_projection_messages
                       (message_id, thread_id, run_id, role, created_at, payload_json)
                       VALUES (?,?,?,?,?,?)""",
                    (
                        f"m-batch-{i}",
                        "th-scout",
                        "r-s1",
                        "assistant",
                        f"2026-06-01T08:20:{i:02d}Z",
                        json.dumps({"text": f"Batch note {i}"}),
                    ),
                )
            conn.execute(
                """INSERT INTO orchestration_v2_projection_messages
                   (message_id, thread_id, run_id, role, created_at, payload_json)
                   VALUES (?,?,?,?,?,?)""",
                (
                    "m-huge",
                    "th-scout",
                    "r-s1",
                    "assistant",
                    "2026-06-01T08:25:00Z",
                    json.dumps({"text": "HUGE_" + ("B" * 30000)}),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        memlog.sync_bot(self.root, "scout", t3_db=self.t3_db)

        # FTS5 SQL query works & denied functions fail with SQL_DENIED
        q_fts = memlog.query_events(
            self.root,
            "scout",
            "SELECT e.seq, e.body FROM events_fts f JOIN events e ON e.seq = f.rowid WHERE events_fts MATCH '\"Archived\"'",
        )
        self.assertEqual(q_fts["count"], 1)
        with self.assertRaises(memlog.MemlogError) as ctx:
            memlog.query_events(self.root, "scout", "SELECT load_extension('evil')")
        self.assertEqual(ctx.exception.exit_code, memlog.SQL_DENIED)

        # Row 0 oversized is bounded & GROUP BY works across > 50 rows
        q_big = memlog.query_events(self.root, "scout", "SELECT body FROM events WHERE body LIKE 'HUGE_%' LIMIT 1")
        self.assertTrue(q_big["truncated"])
        self.assertLessEqual(len(json.dumps(q_big["rows"][0]).encode("utf-8")), memlog.MAX_QUERY_BYTES)
        q_grp = memlog.query_events(
            self.root, "scout", "SELECT source, COUNT(*) AS n FROM events GROUP BY source ORDER BY n DESC"
        )
        self.assertGreaterEqual(q_grp["rows"][0]["n"], 60)

    def test_runtime_requests_dates_unicode_and_raw_fts_errors(self) -> None:
        conn = sqlite3.connect(self.t3_db)
        try:
            conn.execute(
                "INSERT INTO orchestration_v2_projection_runtime_requests VALUES (?,?,?,?,?,?,?)",
                (
                    "req-cmd-1",
                    "th-scout",
                    "command",
                    "resolved",
                    "2026-06-01T08:02:00Z",
                    "2026-06-01T08:02:05Z",
                    json.dumps({"command": "echo hi"}),
                ),
            )
            conn.execute(
                """INSERT INTO orchestration_v2_projection_messages
                   (message_id, thread_id, run_id, role, created_at, payload_json)
                   VALUES (?,?,?,?,?,?)""",
                (
                    "m-uni",
                    "th-scout",
                    "r-s1",
                    "assistant",
                    "2026-06-02T14:30:00Z",
                    json.dumps({"text": "Reviewed café résumé notes"}),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        (self.root / "shared" / "log").mkdir(parents=True, exist_ok=True)
        (self.root / "shared" / "log" / "README.md").write_text("# Readme\n- Not a monthly log\n", encoding="utf-8")

        memlog.sync_all(self.root, t3_db=self.t3_db)

        # Non-user_input runtime_request goes to t3_tool, not t3_request / L1 decisions
        q_tool = memlog.query_events(
            self.root, "scout", "SELECT event_type FROM events WHERE source = 't3_tool' AND event_type = 'command'"
        )
        self.assertEqual(q_tool["count"], 1)
        l1 = "\n".join(memlog.format_l1_index(self.root, "scout"))
        self.assertNotIn("runtime request", l1)

        # Year rollover, invalid date, inclusive date-only --until
        ref_jan = dt.datetime(2027, 1, 2, 9, 0, tzinfo=UTC)
        self.assertTrue(memlog._resolve_yearless_date(11, 26, 8, 10, ref_jan).startswith("2026-11-"))
        self.assertEqual(memlog._resolve_yearless_date(80, 81, 0, 0, ref_jan), "")
        self.assertEqual(memlog.search_events(self.root, "scout", "café", until="2026-06-02")["count"], 1)

        # Invalid raw FTS -> MemlogError(BAD_INPUT)
        with self.assertRaises(memlog.MemlogError) as ctx:
            memlog.search_events(self.root, "scout", "!!!", raw_fts=True)
        self.assertEqual(ctx.exception.exit_code, memlog.BAD_INPUT)

        # Unicode query matches
        self.assertEqual(memlog.search_events(self.root, "scout", "café résumé")["count"], 1)

        # Non-YYYY-MM README.md in shared/log does not corrupt dateRange, and 7-digit ISO normalizes cleanly
        desc = memlog.describe_bot(self.root, "router")
        self.assertFalse((desc["dateRange"]["latest"] or "").startswith("README"))
        self.assertEqual(memlog.normalize_iso_utc("2026-06-01T01:02:03.1234567Z"), "2026-06-01T01:02:03.123Z")


if __name__ == "__main__":
    unittest.main()
