"""Cross-cutting regression tests covering CLI, scheduling, onboarding, and security invariants."""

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


def GOOD_MEM() -> dict[str, float]:
    return {"commit_frac": 0.40, "free_gb": 12.0, "total_gb": 32.0}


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
                sys.executable,
                "-I",
                str(CLI_ENTRY),
                "init",
                "--root",
                str(self.root),
                "--owner",
                "Alex",
                "--digest-slots",
                "8:30,13:00,18:30",
                "--timezone",
                "+10:00",
                "--secrets-dir",
                str(self.secrets),
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            timeout=20,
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
            self.root,
            owner_name="Alex",
            timezone="UTC",
            scheduler_mode="t3-only",
            secrets_dir=self.secrets,
            t3_db_path=str(self.t3_db),
        )
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        scaffold.wire_bot(self.root, slug="emails", thread_id="th-e")
        platform_ops.write_secret_file(platform_ops.secret_wake_path("router", self.secrets), "https://relay.example/r")
        create_fixture_t3_db(self.t3_db, threads=[{"thread_id": "th-r"}, {"thread_id": "th-e"}])

        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        msg = bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="ask",
            kind="task",
            needs_owner=True,
            now=t,
            root=self.root,
        )
        self.assertEqual(msg["not_before"], fmt_utc(t))
        res = dispatch.dispatch_once(
            only_bot="router",
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(len(res["sent"]), 1)

    def test_utc_timestamp_normalization_across_mixed_offsets(self) -> None:
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="+10:00",
            secrets_dir=self.secrets,
            t3_db_path=str(self.t3_db),
        )
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        platform_ops.write_secret_file(platform_ops.secret_wake_path("router", self.secrets), "https://relay.example/r")
        create_fixture_t3_db(self.t3_db, threads=[{"thread_id": "th-r"}])

        # Local time 13:00+10:00 == 03:00Z; message scheduled for 12:00Z (9h in the future!)
        tz10 = dt.timezone(dt.timedelta(hours=10))
        t_local = dt.datetime(2026, 6, 1, 13, 0, tzinfo=tz10)
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="future",
            kind="task",
            wake="now",
            not_before="2026-06-01T12:00:00Z",
            now=t_local,
            root=self.root,
        )
        res = dispatch.dispatch_once(
            now=t_local,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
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
                self.root,
                t,
                schtasks_fn=lambda n=tname: [
                    {"taskName": n, "state": "ready", "lastTaskResult": 0, "lastRunTime": stale_iso}
                ],
            )
            self.assertEqual(len(probs), 1, f"failed to detect stale dispatch for {tname}")
            self.assertEqual(probs[0]["status"], "stale")

    def test_non_worker_digest_items_render_and_trigger_content(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        create_fixture_t3_db(self.t3_db, threads=[])
        t = dt.datetime(2026, 6, 1, 8, 30, tzinfo=UTC)
        bus.send_message(
            from_bot="router",
            to_bot="router",
            slug="welcome",
            kind="fyi",
            wake="digest",
            headline="t3po fleet initialized",
            now=t,
            root=self.root,
        )
        pf = dashboard.run_digest_preflight(
            self.root,
            title="Morning digest",
            slot="08:30",
            status_data={"dbConnected": True, "bots": [], "threadStatus": {}},
            now=t,
        )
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
            from_bot="emails",
            to_bot="router",
            slug="dec",
            kind="task",
            needs_owner=True,
            owner_view=False,
            now=t_old,
            root=self.root,
        )
        bus.ack_message(msg_id=m["id"], revision=1, bot="router", now=t_old, root=self.root)
        create_fixture_t3_db(
            self.t3_db,
            threads=[{"thread_id": "th-r"}, {"thread_id": "th-e"}],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-e",
                    "status": "completed",
                    "requested_at": "2026-06-01T09:00:00Z",
                    "completed_at": "2026-06-01T09:05:00Z",
                },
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
        utf8_body = "Status — “all clear” → 3 archived · 0 urgent\n".encode()
        r1 = subprocess.run(
            [
                sys.executable,
                "-I",
                str(launcher),
                "bus",
                "send",
                "--from",
                "emails",
                "--to",
                "router",
                "--slug",
                "utf8",
                "--wake",
                "digest",
                "--body-file",
                "-",
                "--no-dispatch",
                "--json",
            ],
            input=utf8_body,
            capture_output=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr.decode("utf-8", errors="replace"))

        # UTF-8 with BOM piped into `secret set-wake --stdin`
        bom_url = "\ufeffhttps://relay.example/bom-safe\n".encode("utf-8")
        r2 = subprocess.run(
            [sys.executable, "-I", str(launcher), "secret", "set-wake", "--bot", "emails", "--stdin"],
            input=bom_url,
            capture_output=True,
            env=env,
            timeout=20,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr.decode("utf-8", errors="replace"))
        self.assertEqual(platform_ops.load_webhook_url("emails", self.secrets), "https://relay.example/bom-safe")

    def test_emails_on_demand_schedule_validation_and_unpause_deny_rules(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC")
        # Invalid schedule fails fast
        with self.assertRaises(ValueError):
            scaffold.add_bot(self.root, slug="bad", name="Bad", blueprint="custom", schedule="every tuesday maybe")

        # On-demand emails omits EM-1.md
        scaffold.add_bot(
            self.root,
            slug="emails-od",
            name="Emails OD",
            blueprint="emails",
            schedule="none",
            mcp_provider="claude_ai_gmail",
        )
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
            tasks=[
                {
                    "task_id": "task-w-s",
                    "title": "W-WAKE Scout wake",
                    "prompt": parsed["prompt"],
                    "schedule": {
                        "type": "webhook",
                        "filters": [{"path": "body.wake", "op": "equals", "value": "now"}],
                        "dedupe": {"replayKey": "{{body.attemptId}}"},
                        "maxDeliveryAgeMinutes": 10,
                    },
                    "thread_id": None,
                    "thread_mode": "fresh_session",
                }
            ],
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
        self.assertTrue(
            platform_ops.match_t3_process_name("/usr/bin/t3-code --user-data-dir=/tmp/t3", argv0="/usr/bin/t3-code")
        )

        # Tracker HTML contains strict numeric regex so ISO dates sort chronologically
        th = tracker.render_tracker_html("| Date | Name |\n|---|---|\n| 2026-06-01 | A |\n| 2026-05-15 | B |\n")
        self.assertIn("numRe.test(av)", th)

    def test_ack_releases_reservation_and_t3_only_followup_succeeds(self) -> None:
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="UTC",
            scheduler_mode="t3-only",
            secrets_dir=self.secrets,
            t3_db_path=str(self.t3_db),
        )
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        scaffold.wire_bot(self.root, slug="emails", thread_id="th-e")
        platform_ops.write_secret_file(platform_ops.secret_wake_path("emails", self.secrets), "https://relay.example/e")
        create_fixture_t3_db(self.t3_db, threads=[{"thread_id": "th-r"}, {"thread_id": "th-e"}])

        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        m1 = bus.send_message(
            from_bot="router", to_bot="emails", slug="w1", kind="task", wake="now", now=t, root=self.root
        )
        r1 = dispatch.dispatch_once(
            only_bot="emails",
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(len(r1["sent"]), 1)
        bus.ack_message(msg_id=m1["id"], revision=1, bot="emails", now=t + dt.timedelta(seconds=20), root=self.root)

        # Follow-up 45s later (inside old 3m TTL) must dispatch immediately rather than stranding `deferred_busy`!
        t2 = t + dt.timedelta(seconds=45)
        bus.send_message(from_bot="router", to_bot="emails", slug="w2", kind="task", wake="now", now=t2, root=self.root)
        r2 = dispatch.dispatch_once(
            only_bot="emails",
            now=t2,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(len(r2["sent"]), 1)

    def test_digest_cadence_single_slot_and_slot_path_traversal_blocked(self) -> None:
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="UTC",
            digest_slots=[{"id": "DG-1", "time": "08:30", "title": "Morning"}],
            t3_db_path=str(self.t3_db),
        )
        create_fixture_t3_db(self.t3_db, threads=[])
        cfg = load_config(self.root)
        self.assertEqual(dispatch.digest_expected_cadence_min(cfg), 1440)

        # Single-slot digest ran 23h ago -> NOT stale (cadence=1440m -> stale after 2160m)
        t0 = dt.datetime(2026, 6, 1, 8, 30, tzinfo=UTC)
        dispatch.digest_gate("8:30", now=t0, root=self.root, t3_db=self.t3_db)  # unpadded 8:30 normalized cleanly
        probs = dispatch.check_probe_heartbeats(self.root, t0 + dt.timedelta(hours=23))
        self.assertEqual(probs, [])

        # Path traversal in --slot MUST raise ValueError and write nothing outside workspace
        with self.assertRaises(ValueError):
            dashboard.render_dashboard(self.root, title="x", view="digest", slot="/../../../../escaped")
        with self.assertRaises(ValueError):
            dispatch.digest_gate("../escaped", root=self.root, t3_db=self.t3_db)

    def test_current_run_resolved_needs_owner_settles_and_health_gate_skips_self(self) -> None:
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails")
        scaffold.wire_bot(self.root, slug="router", thread_id="th-r")
        scaffold.wire_bot(self.root, slug="emails", thread_id="th-e")

        # Current-run needs_owner (owner_view=False) acked in router -> must unblock settle immediately!
        t_run = dt.datetime(2026, 6, 1, 8, 15, tzinfo=UTC)
        m = bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="q1",
            kind="task",
            needs_owner=True,
            owner_view=False,
            now=t_run + dt.timedelta(seconds=30),
            root=self.root,
        )
        bus.ack_message(msg_id=m["id"], revision=1, bot="router", now=t_run + dt.timedelta(minutes=2), root=self.root)
        create_fixture_t3_db(
            self.t3_db,
            threads=[{"thread_id": "th-r"}, {"thread_id": "th-e"}],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-e",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:15:00Z",
                    "completed_at": "2026-06-01T08:16:00Z",
                }
            ],
        )
        t_chk = dt.datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        st = botd.collect_status(self.root, db_path=self.t3_db, last_messages=True, now=t_chk)
        self.assertEqual([c["folder"] for c in botd.compute_settle_candidates(self.root, st, now=t_chk)], ["emails"])

        # health_gate after 72h weekend sleep must NOT flag itself stale!
        t_fri = dt.datetime(2026, 6, 5, 7, 30, tzinfo=UTC)
        bus.probe_commit(
            probe_id="health-gate",
            bot="router",
            expected_cadence_min=1500,
            status="ok",
            summary="green",
            now=t_fri,
            root=self.root,
        )
        t_mon = t_fri + dt.timedelta(hours=72)
        hg = dispatch.health_gate(dry_run=True, now=t_mon, root=self.root, t3_db=self.t3_db)
        self.assertFalse(any("probe/scheduler" in r for r in hg["reasons"]))

    def test_py310_7digit_iso_scheduler_parsers_spaced_gfm_custom_mcp_and_uninit_guard(self) -> None:
        from t3po.core import parse_iso

        # Python 3.10 compatibility: 7 fractional digits (.ToString('o')) parse cleanly
        dt7 = parse_iso("2026-12-02T18:46:45.1234567+10:00")
        self.assertIsNotNone(dt7)
        assert dt7 is not None
        self.assertEqual(dt7.microsecond, 123456)

        # macOS launchctl print & Linux systemd show real exit codes + timestamps
        lc_fail = "gui/501/io.t3po.ws.dispatch = {\n  state = not running\n  last exit code = 127\n}\n"
        self.assertEqual(scheduler.parse_launchctl_print(lc_fail), {"state": "ready", "lastTaskResult": 127})
        lc_dis = "gui/501/io.t3po.ws.dispatch = {\n  disabled = true\n}\n"
        self.assertEqual(scheduler.parse_launchctl_print(lc_dis)["state"], "disabled")

        sd = scheduler.parse_systemd_show(
            "ActiveState=active\nLastTriggerUSec=Mon 2026-06-01 08:30:00 UTC\n",
            "ActiveState=failed\nResult=exit-code\nExecMainStatus=2\nExecMainExitTimestamp=Mon 2026-06-01 08:30:05 UTC\n",
        )
        self.assertEqual(sd["state"], "error")
        self.assertEqual(sd["lastTaskResult"], 2)
        self.assertEqual(sd["lastRunTime"], "2026-06-01T08:30:05Z")

        # Spaced GFM separator `| --- | --- |` in pending-decisions.md must NOT create a bogus decision
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        (self.root / "shared" / "pending-decisions.md").write_text(
            "# Pending Decisions\n\n| # | Decision | From | Deadline | Options |\n| --- | --- | --- | --- | --- |\n",
            encoding="utf-8",
        )
        pf = dashboard.run_digest_preflight(
            self.root, title="Morning", slot="08:30", status_data={"dbConnected": True, "bots": [], "threadStatus": {}}
        )
        self.assertFalse(pf["hasContent"])

        # `--mcp-provider custom` without `--custom-mcp-prefix` fails closed!
        with self.assertRaises(ValueError):
            scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails", mcp_provider="custom")

        # `google_gmail` denies BOTH hyphen and underscore draft tool names
        g_deny = scaffold.build_mail_deny_rules("google_gmail", allow_drafts=False)
        self.assertIn("mcp__google-gmail__*draft*", g_deny)
        self.assertIn("mcp__google_gmail__*draft*", g_deny)

        # Unpausing `emails` cleans PAUSED banner and Mail MCP line in CONTEXT.md & instructions.md
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails", mcp_provider="none")
        self.assertIn("Status: PAUSED", (self.root / "emails" / "CONTEXT.md").read_text(encoding="utf-8"))
        scaffold.wire_bot(self.root, slug="emails", status="active", mcp_provider="google_gmail")
        self.assertNotIn("Status: PAUSED", (self.root / "emails" / "CONTEXT.md").read_text(encoding="utf-8"))
        self.assertNotIn("None connected yet", (self.root / "emails" / "instructions.md").read_text(encoding="utf-8"))

        # Uninitialized workspace path fails fast on sync / add-bot / wire-bot / remove-bot / upgrade
        missing = Path(self.tmp.name) / "nonexistent-ws"
        with self.assertRaises(ValueError):
            scaffold.add_bot(missing, slug="scout", name="Scout")
        with self.assertRaises(ValueError):
            scaffold.sync_workspace(missing)
        self.assertFalse(missing.exists())

    def test_cold_start_onboarding_invariants(self) -> None:
        from unittest import mock

        from t3po import cli as t3po_cli
        from t3po.config import default_config, timezone_warning

        # 1. Time-of-day digest slot labeling ("08:30,18:30" -> Morning + Evening, NOT Midday)
        slots2 = t3po_cli._parse_digest_slots("08:30,18:30")
        assert slots2 is not None
        self.assertEqual([s["title"] for s in slots2], ["Morning digest", "Evening digest"])
        slots_dup = t3po_cli._parse_digest_slots("08:00,10:30")
        assert slots_dup is not None
        self.assertEqual([s["title"] for s in slots_dup], ["Morning digest", "Digest 10:30"])
        slots_custom = t3po_cli._parse_digest_slots("08:30=AM,18:30=PM")
        assert slots_custom is not None
        self.assertEqual([s["title"] for s in slots_custom], ["AM", "PM"])

        # 2. --no-quiet-hours with empty quiet_from/quiet_until must NOT crash
        cfg_nq = default_config(quiet_hours_enabled=False, quiet_from="", quiet_until="")
        self.assertFalse(cfg_nq["admission"]["quiet_hours_enabled"])
        self.assertEqual(cfg_nq["admission"]["quiet_from"], "22:00")
        self.assertEqual(cfg_nq["admission"]["quiet_until"], "07:00")

        # 3. Preflight exposes suggestedOwner, defaultWorkspace, zoneinfoAvailable; timezone_warning catches missing tzdata
        pre = scaffold.run_preflight(self.root)
        self.assertIn("suggestedOwner", pre)
        self.assertIn("defaultWorkspace", pre)
        self.assertIn("zoneinfoAvailable", pre)
        self.assertEqual(timezone_warning("local"), "")
        self.assertEqual(timezone_warning("UTC"), "")
        self.assertEqual(timezone_warning("+10:00"), "")
        self.assertIn("could not be loaded", timezone_warning("Mars/Olympus_Mons"))

        # 4. parse_days accepts weekdays/weekends; live_schedule accepts empty weekdays: [] as daily
        self.assertEqual(botd.parse_days("weekdays"), (1, 2, 3, 4, 5))
        self.assertEqual(botd.parse_days("weekends"), (0, 6))
        self.assertEqual(
            botd.parse_schedule_spec("fixed_time 08:15 weekdays"),
            {"type": "fixed_time", "time": "08:15", "days": (1, 2, 3, 4, 5)},
        )
        self.assertEqual(
            botd.live_schedule({"type": "fixed_time", "timeOfDay": "08:15", "weekdays": []}),
            ("ok", {"type": "fixed_time", "time": "08:15", "days": None}),
        )

        # 5. Full dashboard renders queued router/system digest notices (Phase 4 welcome item)
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="UTC",
            scheduler_mode="t3-only",
            digest_slots=[],
            t3_db_path=str(self.t3_db),
        )
        create_fixture_t3_db(self.t3_db, threads=[])
        fw = (self.root / "shared" / "FRAMEWORK.md").read_text(encoding="utf-8")
        self.assertIn("none (disabled)", fw)
        self.assertNotIn("08:30, 13:00, 18:30", fw)
        rt1 = (self.root / "router" / "tasks" / "RT-1.md").read_text(encoding="utf-8")
        self.assertNotIn("Ack the triggering `RT-1` gate row", rt1)

        bus.send_message(
            from_bot="router",
            to_bot="router",
            slug="setup-complete",
            kind="fyi",
            wake="digest",
            headline="t3po fleet initialized",
            root=self.root,
        )
        d1 = dashboard.render_dashboard(
            self.root,
            title="t3po dashboard",
            view="full",
            status_data={"dbConnected": True, "bots": [], "threadStatus": {}},
        )
        self.assertEqual(d1["exitCode"], 0)
        html_txt = (self.root / "router" / "state" / "dashboard.html").read_text(encoding="utf-8")
        self.assertIn("t3po fleet initialized", html_txt)
        self.assertIn("t3po &amp; system", html_txt)

        # 6. Non-default interpreter path preserved in _short_cli (e.g. Homebrew python3.12 vs /usr/bin/python3)
        with mock.patch("shutil.which", return_value="/usr/bin/python3"):
            sc_cmd = scaffold._short_cli(self.root, {"python_path": "/opt/homebrew/bin/python3.12"})
            self.assertTrue(sc_cmd.startswith("/opt/homebrew/bin/python3.12 -I "))

        # 7. Paused emails CONTEXT.md reminds about EM-1 task wiring & Windows PS uses USERDOMAIN\USERNAME
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails", mcp_provider="none")
        ctx_txt = (self.root / "emails" / "CONTEXT.md").read_text(encoding="utf-8")
        self.assertIn("--task-id EM-1=", ctx_txt)
        ps = scheduler.render_windows_ps(self.root, load_config(self.root), action="install")
        self.assertIn("$env:USERDOMAIN", ps)

    def test_workspace_detection_shadow_flip_and_mcp_switching(self) -> None:
        from t3po.config import find_workspace_root, is_t3po_workspace

        # 1. Unrelated app config.json in cwd/ancestor must NOT be misdetected as a t3po workspace
        app_dir = Path(self.tmp.name) / "some-app"
        sub_dir = app_dir / "nested"
        sub_dir.mkdir(parents=True)
        (app_dir / "config.json").write_text('{"port": 3000, "env": "dev"}\n', encoding="utf-8")
        self.assertFalse(is_t3po_workspace(app_dir))
        found = find_workspace_root(explicit=None, cwd=sub_dir)
        self.assertNotEqual(found, app_dir)

        # preflight --t3-db honors explicit DB path and reports checkedWorkspace
        create_fixture_t3_db(self.t3_db, threads=[])
        r_pre = subprocess.run(
            [
                sys.executable,
                "-I",
                str(CLI_ENTRY),
                "preflight",
                "--root",
                str(app_dir),
                "--t3-db",
                str(self.t3_db),
                "--json",
            ],
            capture_output=True,
            text=True,
            cwd=str(sub_dir),
            timeout=20,
        )
        self.assertEqual(r_pre.returncode, 0, r_pre.stderr)
        pre = json.loads(r_pre.stdout)
        self.assertFalse(pre["workspaceExists"])
        self.assertTrue(pre["t3DbFound"])
        self.assertEqual(Path(pre["t3DbPath"]).resolve(), self.t3_db.resolve())
        self.assertEqual(Path(pre["checkedWorkspace"]).resolve(), app_dir.resolve())

        # 2. Shadow-flip updates instructions.md automatically and CONTEXT.md has zero stale SHADOW text
        scaffold.init_workspace(self.root, owner_name="Alex", timezone="UTC", t3_db_path=str(self.t3_db))
        scaffold.add_bot(self.root, slug="emails", name="Emails", blueprint="emails", mcp_provider="google_gmail")
        scaffold.add_bot(self.root, slug="scout", name="Scout", blueprint="custom", role="Watch feeds")
        for slug in ("emails", "scout"):
            self.assertNotIn("SHADOW MODE ACTIVE", (self.root / slug / "CONTEXT.md").read_text(encoding="utf-8"))
            self.assertIn("SHADOW MODE ACTIVE", (self.root / slug / "instructions.md").read_text(encoding="utf-8"))
            scaffold.wire_bot(self.root, slug=slug, shadow=False)
            self.assertNotIn("SHADOW MODE ACTIVE", (self.root / slug / "instructions.md").read_text(encoding="utf-8"))
            self.assertIn("- **Mode:** LIVE", (self.root / slug / "instructions.md").read_text(encoding="utf-8"))

        # 3. Preset labels have no inner backticks; switching mail MCP refreshes CONTEXT + Tool hint + Drafts; google_gmail denies filter/label mutations
        for pname, pmeta in scaffold.MAIL_MCP_PRESETS.items():
            self.assertNotIn("`", pmeta["label"], f"preset {pname} label should not contain backticks")
        g_deny = scaffold.build_mail_deny_rules("google_gmail", allow_drafts=False)
        for tool in (
            "mcp__google-gmail__create_filter",
            "mcp__google-gmail__create_label",
            "mcp__google-gmail__update_label",
        ):
            self.assertIn(tool, g_deny)

        scaffold.wire_bot(self.root, slug="emails", mcp_provider="claude_ai_gmail", allow_drafts=True)
        e_ctx = (self.root / "emails" / "CONTEXT.md").read_text(encoding="utf-8")
        e_ins = (self.root / "emails" / "instructions.md").read_text(encoding="utf-8")
        self.assertIn("via `claude.ai Gmail connector`.", e_ctx)
        self.assertIn("- **Mail MCP:** claude.ai Gmail connector", e_ins)
        self.assertIn("Drafts only when Alex explicitly asks", e_ins)
        self.assertIn("`search_threads, get_thread, get_message, label_thread, unlabel_thread`", e_ins)

        # 4. bin/t3po.py enforces its own workspace root even when T3PO_ROOT env points elsewhere
        ws_b = Path(self.tmp.name) / "ws-b"
        scaffold.init_workspace(ws_b, owner_name="Taylor", timezone="UTC")
        env_other = {**os.environ, "T3PO_ROOT": str(self.root)}
        r_b = subprocess.run(
            [sys.executable, "-I", str(ws_b / "bin" / "t3po.py"), "preflight", "--json"],
            capture_output=True,
            text=True,
            env=env_other,
            timeout=20,
        )
        self.assertEqual(r_b.returncode, 0, r_b.stderr)
        self.assertEqual(Path(json.loads(r_b.stdout)["checkedWorkspace"]).resolve(), ws_b.resolve())

        # 5. parse_schedule_spec rejects out-of-range HH:MM and sub-minute intervals
        self.assertIsNone(botd.parse_schedule_spec("fixed_time 25:99 daily"))
        self.assertIsNone(botd.parse_schedule_spec("fixed_time 12:60 Mon-Fri"))
        self.assertIsNone(botd.parse_schedule_spec("interval 0h"))
        self.assertIsNone(botd.parse_schedule_spec("interval 0.5m"))
        self.assertIsNotNone(botd.parse_schedule_spec("fixed_time 00:00 daily"))
        self.assertIsNotNone(botd.parse_schedule_spec("interval 1m"))


if __name__ == "__main__":
    unittest.main()
