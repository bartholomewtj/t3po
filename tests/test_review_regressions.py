"""Regression tests covering every finding from the independent code & security review."""
from __future__ import annotations

import datetime as dt
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers import REPO_ROOT, create_fixture_t3_db
from t3po import botd, bus, dashboard, dispatch, platform_ops, scaffold, scheduler, tracker
from t3po.config import load_config
from t3po.core import fmt_utc

CLI_ENTRY = REPO_ROOT / "t3po_cli.py"
UTC = dt.timezone.utc
GOOD_MEM = lambda: {"commit_frac": 0.40, "free_gb": 12.0, "total_gb": 32.0}


class ReviewRegressionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-reg-")
        self.root = Path(self.tmp.name) / "ws"
        self.secrets = Path(self.tmp.name) / "secrets"
        self.t3_db = Path(self.tmp.name) / "statev2.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_init_accepts_root_after_subcommand_and_normalizes_hhmm(self) -> None:
        # Exact README.md / SETUP.md command order (`init --root ...`) + unpadded 8:30
        r = subprocess.run(
            [
                sys.executable, "-I", str(CLI_ENTRY),
                "init", "--root", str(self.root), "--owner", "Alex",
                "--digest-slots", "8:30,13:00,18:30", "--timezone", "+10:00",
                "--secrets-dir", str(self.secrets), "--json",
            ],
            capture_output=True, text=True, cwd=str(REPO_ROOT), timeout=20,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        cfg = load_config(self.root)
        self.assertEqual(cfg["scheduler"]["digest_slots"][0]["time"], "08:30")
        # Also verify t3.json scripts have `id`, `runOnWorktreeCreate`, and PowerShell-safe command
        t3j = json.loads((self.root / "router" / "t3.json").read_text(encoding="utf-8"))
        for sc in t3j["scripts"]:
            self.assertIn("id", sc)
            self.assertIn("runOnWorktreeCreate", sc)
            if " " not in cfg["python_path"]:
                self.assertFalse(sc["command"].startswith('"'))

    def test_t3_only_zero_coalescing_dispatches_immediately(self) -> None:
        scaffold.init_workspace(
            self.root, owner_name="Alex", timezone="UTC", scheduler_mode="t3-only",
            secrets_dir=self.secrets, t3_db_path=str(self.t3_db),
        )
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        scaffold.wire_bot(self.root, slug="emails", thread_id="th-e")
        platform_ops.write_secret_file(platform_ops.secret_wake_path("router", self.secrets), "https://relay.example/r")
        create_fixture_t3_db(self.t3_db, threads=[{"thread_id": "th-r"}, {"thread_id": "th-e"}])

        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        msg = bus.send_message(
            from_bot="emails", to_bot="router", slug="ask", kind="task", needs_owner=True,
            now=t, root=self.root,
        )
        self.assertEqual(msg["not_before"], fmt_utc(t))
        res = dispatch.dispatch_once(
            only_bot="router", now=t, root=self.root, t3_db=self.t3_db, sdir=self.secrets,
            mem_fn=GOOD_MEM, t3_alive_fn=lambda: True, post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(len(res["sent"]), 1)

    def test_utc_timestamp_normalization_across_mixed_offsets(self) -> None:
        scaffold.init_workspace(
            self.root, owner_name="Alex", timezone="+10:00", secrets_dir=self.secrets, t3_db_path=str(self.t3_db),
        )
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        platform_ops.write_secret_file(platform_ops.secret_wake_path("router", self.secrets), "https://relay.example/r")
        create_fixture_t3_db(self.t3_db, threads=[{"thread_id": "th-r"}])

        # Local time 13:00+10:00 == 03:00Z; message scheduled for 12:00Z (9h in the future!)
        tz10 = dt.timezone(dt.timedelta(hours=10))
        t_local = dt.datetime(2026, 6, 1, 13, 0, tzinfo=tz10)
        bus.send_message(
            from_bot="emails", to_bot="router", slug="future", kind="task", wake="now",
            not_before="2026-06-01T12:00:00Z", now=t_local, root=self.root,
        )
        res = dispatch.dispatch_once(
            now=t_local, root=self.root, t3_db=self.t3_db, sdir=self.secrets,
            mem_fn=GOOD_MEM, t3_alive_fn=lambda: True, post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(res["status"], "idle")
        self.assertEqual(res["sent"], [])

    def test_windows_scheduler_omits_atlogon_and_cross_os_dispatch_heartbeat(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC")
        ps = scheduler.render_windows_ps(self.root, load_config(self.root), action="install")
        self.assertNotIn("-AtLogOn", ps)

        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        stale_iso = fmt_utc(t - dt.timedelta(minutes=25))
        for tname in ("t3po-ws-Dispatch", "io.t3po.ws.dispatch.plist", "t3po-ws-dispatch.timer"):
            probs = dispatch.check_probe_heartbeats(
                self.root, t,
                schtasks_fn=lambda n=tname: [{"taskName": n, "state": "ready", "lastTaskResult": 0, "lastRunTime": stale_iso}],
            )
            self.assertEqual(len(probs), 1, f"failed to detect stale dispatch for {tname}")
            self.assertEqual(probs[0]["status"], "stale")

    def test_non_worker_digest_items_render_and_trigger_content(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        create_fixture_t3_db(self.t3_db, threads=[])
        t = dt.datetime(2026, 6, 1, 8, 30, tzinfo=UTC)
        bus.send_message(
            from_bot="router", to_bot="router", slug="welcome", kind="fyi", wake="digest",
            headline="t3po fleet initialized", now=t, root=self.root,
        )
        pf = dashboard.run_digest_preflight(self.root, title="Morning digest", slot="08:30", status_data={"dbConnected": True, "bots": [], "threadStatus": {}}, now=t)
        self.assertTrue(pf["hasContent"])
        self.assertEqual(pf["digest"]["cards"][0]["id"], "system")
        self.assertIn("t3po fleet initialized", pf["digest"]["cards"][0]["headline"])

    def test_resolved_needs_owner_does_not_deadlock_settle_or_archive(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        scaffold.wire_bot(self.root, slug="emails", thread_id="th-e")

        t_old = dt.datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
        t_now = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        # Worker ran again later (`th-e` requestedAt 09:00 on Jun 1), while an old needs_owner (owner_view=0) was acked on Apr 1
        m = bus.send_message(
            from_bot="emails", to_bot="router", slug="dec", kind="task", needs_owner=True, owner_view=False,
            now=t_old, root=self.root,
        )
        bus.ack_message(msg_id=m["id"], revision=1, bot="router", now=t_old, root=self.root)
        create_fixture_t3_db(
            self.t3_db,
            threads=[{"thread_id": "th-r"}, {"thread_id": "th-e"}],
            runs=[
                {"run_id": "r1", "thread_id": "th-e", "status": "completed", "requested_at": "2026-06-01T09:00:00Z", "completed_at": "2026-06-01T09:05:00Z"},
            ],
        )
        st = botd.collect_status(self.root, db_path=self.t3_db, last_messages=True, now=t_now)
        cands = botd.compute_settle_candidates(self.root, st, now=t_now)
        self.assertEqual([c["folder"] for c in cands], ["emails"])

        arch = bus.archive_bus(days=30, apply=False, now=t_now, root=self.root)
        self.assertEqual(arch["eligible_messages"], 1)

    def test_utf8_stdin_body_and_bom_secret_under_python_I(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", secrets_dir=self.secrets)
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        launcher = self.root / "bin" / "t3po.py"
        env = {**os.environ, "T3PO_SECRETS_DIR": str(self.secrets)}

        # UTF-8 curly quotes + em-dash + arrow via stdin under `python -I`
        utf8_body = "Status — “all clear” → 3 archived · 0 urgent\n".encode("utf-8")
        r1 = subprocess.run(
            [
                sys.executable, "-I", str(launcher),
                "bus", "send", "--from", "emails", "--to", "router", "--slug", "utf8",
                "--wake", "digest", "--body-file", "-", "--no-dispatch", "--json",
            ],
            input=utf8_body, capture_output=True, env=env, timeout=20,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr.decode("utf-8", errors="replace"))

        # UTF-8 with BOM piped into `secret set-wake --stdin`
        bom_url = "\ufeffhttps://relay.example/bom-safe\n".encode("utf-8")
        r2 = subprocess.run(
            [sys.executable, "-I", str(launcher), "secret", "set-wake", "--bot", "emails", "--stdin"],
            input=bom_url, capture_output=True, env=env, timeout=20,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(platform_ops.load_webhook_url("emails", self.secrets), "https://relay.example/bom-safe")

    def test_emails_on_demand_schedule_validation_and_unpause_deny_rules(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC")
        # Invalid schedule fails fast
        with self.assertRaises(ValueError):
            scaffold.add_bot(self.root, slug="bad", name="Bad", blueprint="custom", schedule="every tuesday maybe")

        # On-demand emails omits EM-1.md
        scaffold.add_bot(self.root, slug="emails-od", name="Emails OD", blueprint="emails", schedule="none", mcp_provider="claude_ai_gmail")
        self.assertFalse((self.root / "emails-od" / "tasks" / "EM-1.md").exists())

        # Start paused with mcp_provider=none, then unpause via wire-bot with google_gmail -> regenerates deny + activates EM-1
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails", mcp_provider="none")
        s1 = json.loads((self.root / "emails" / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(s1["permissions"]["deny"], [])
        self.assertIn("- **status:** paused", (self.root / "emails" / "tasks" / "EM-1.md").read_text(encoding="utf-8"))

        scaffold.wire_bot(self.root, slug="emails", status="active", mcp_provider="google_gmail")
        s2 = json.loads((self.root / "emails" / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("mcp__google-gmail__send_message", s2["permissions"]["deny"])
        self.assertIn("- **status:** active", (self.root / "emails" / "tasks" / "EM-1.md").read_text(encoding="utf-8"))

    def test_unbound_task_drift_remove_bot_bus_cleanup_and_security_validation(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        scaffold.add_bot(self.root, slug="scout", name="Scout", blueprint="custom")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        scaffold.wire_bot(self.root, slug="scout", thread_id="th-s", task_updates={"W-WAKE": "task-w-s"})

        # Unbound live task (`thread_id=None`) MUST trigger drift!
        parsed = botd.parse_task_file(self.root / "scout" / "tasks" / "W-WAKE.md")
        create_fixture_t3_db(
            self.t3_db,
            threads=[{"thread_id": "th-r"}, {"thread_id": "th-s"}],
            tasks=[{
                "task_id": "task-w-s", "title": "W-WAKE Scout wake", "prompt": parsed["prompt"],
                "schedule": {"type": "webhook", "filters": [{"path": "body.wake", "op": "equals", "value": "now"}], "dedupe": {"replayKey": "{{body.attemptId}}"}, "maxDeliveryAgeMinutes": 10},
                "thread_id": None, "thread_mode": "fresh_session",
            }],
        )
        st = botd.collect_status(self.root, db_path=self.t3_db)
        self.assertTrue(any(it["kind"] == "thread" and "UNBOUND" in it["detail"] for it in st["tasksDrift"]["items"]))

        # remove-bot clears pending bus rows for removed bot
        bus.send_message(from_bot="router", to_bot="scout", slug="work", kind="task", wake="now", root=self.root)
        rem = scaffold.remove_bot(self.root, slug="scout")
        self.assertEqual(rem["clearedBusRows"], 1)
        self.assertEqual(bus.inbox_messages("scout", root=self.root), [])

        # Path traversal & process args with CLI flags
        with self.assertRaises(ValueError):
            platform_ops.secret_wake_path("../../evil", self.secrets)
        with self.assertRaises(ValueError):
            botd.write_snapshot(self.root, "../../evil")
        with self.assertRaises(ValueError):
            scaffold.wire_bot(self.root, slug="router", task_updates={"MISSING": "id-1"})
        self.assertTrue(platform_ops.match_t3_process_name("/usr/local/bin/t3 --port 3773", argv0="/usr/local/bin/t3"))
        self.assertTrue(platform_ops.match_t3_process_name("/usr/bin/t3-code --user-data-dir=/tmp/t3", argv0="/usr/bin/t3-code"))

        # Tracker HTML contains strict numeric regex so ISO dates sort chronologically
        th = tracker.render_tracker_html("| Date | Name |\n|---|---|\n| 2026-06-01 | A |\n| 2026-05-15 | B |\n")
        self.assertIn("numRe.test(av)", th)


if __name__ == "__main__":
    unittest.main()
