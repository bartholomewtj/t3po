"""Isolated end-to-end smoke test simulating a brand-new user installing t3po via CLI subprocesses."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _helpers import REPO_ROOT, create_fixture_t3_db
from t3po import botd

CLI_ENTRY = REPO_ROOT / "t3po_cli.py"


class EndToEndSmokeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-e2e-")
        self.root = Path(self.tmp.name) / "my-t3po-bots"
        self.secrets = Path(self.tmp.name) / "secrets"
        self.t3_db = Path(self.tmp.name) / "statev2.sqlite"
        self.base_env = {
            **os.environ,
            "T3PO_ASSUME_T3_ALIVE": "1",
            "T3_DB": str(self.t3_db),
            "T3PO_SECRETS_DIR": str(self.secrets),
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run(
        self, args: list[str], *, use_workspace_launcher: bool = False, stdin_text: str | None = None
    ) -> subprocess.CompletedProcess[str]:
        script = (self.root / "bin" / "t3po.py") if use_workspace_launcher else CLI_ENTRY
        cmd = [sys.executable, "-I", str(script), *args]
        return subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            env=self.base_env,
            cwd=str(REPO_ROOT),
            timeout=30,
        )

    def test_full_new_user_lifecycle_via_subprocess(self) -> None:
        # 1. Preflight
        r = self._run(["preflight", "--json"])
        self.assertEqual(r.returncode, 0, r.stderr)
        pre = json.loads(r.stdout)
        self.assertTrue(pre["pythonOk"])

        # 2. Init workspace
        r = self._run(
            [
                "--root",
                str(self.root),
                "init",
                "--owner",
                "Jordan",
                "--router-name",
                "t3po",
                "--timezone",
                "UTC",
                "--secrets-dir",
                str(self.secrets),
                "--t3-env-id",
                "env-smoke",
                "--json",
            ]
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "bin" / "t3po.py").is_file())
        self.assertTrue((self.root / "POLICY.md").is_file())
        self.assertTrue((self.root / "shared" / "FRAMEWORK.md").is_file())
        self.assertFalse((self.root / ".git").exists())

        # 3. Add MCP-aware `emails` bot + `custom` tracker bot via thin workspace launcher!
        r = self._run(
            [
                "add-bot",
                "--slug",
                "emails",
                "--name",
                "Emails",
                "--blueprint",
                "emails",
                "--email-address",
                "jordan@example.com",
                "--mcp-provider",
                "google_gmail",
                "--schedule",
                "fixed_time 08:15 Mon-Fri",
                "--json",
            ],
            use_workspace_launcher=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        email_settings = json.loads((self.root / "emails" / ".claude" / "settings.json").read_text(encoding="utf-8"))
        self.assertIn("mcp__google-gmail__send_message", email_settings["permissions"]["deny"])
        self.assertIn("mcp__google-gmail__*draft*", email_settings["permissions"]["deny"])

        # Also test `none` MCP provider -> paused state cleanly
        r = self._run(
            [
                "add-bot",
                "--slug",
                "mail-later",
                "--name",
                "Mail Later",
                "--blueprint",
                "emails",
                "--mcp-provider",
                "none",
                "--json",
            ],
            use_workspace_launcher=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["status"], "paused")
        # Remove `mail-later` cleanly and verify archive
        r = self._run(["remove-bot", "--slug", "mail-later", "--json"], use_workspace_launcher=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse((self.root / "mail-later").exists())
        self.assertTrue(Path(json.loads(r.stdout)["archivedTo"]).is_dir())

        r = self._run(
            [
                "add-bot",
                "--slug",
                "watcher",
                "--name",
                "Watcher",
                "--blueprint",
                "custom",
                "--role",
                "Watch release notes",
                "--schedule",
                "fixed_time 09:00 Mon-Fri",
                "--use-tracker",
                "--json",
            ],
            use_workspace_launcher=True,
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.root / "watcher" / "state" / "tracker.md").is_file())

        # 4. Wire bots & store webhook URLs safely via stdin (verify URL never printed!)
        for slug, pid, tid, ww_id in (
            ("router", "proj-r", "th-router", "task-w-router"),
            ("emails", "proj-e", "th-emails", "task-w-emails"),
            ("watcher", "proj-w", "th-watcher", "task-w-watcher"),
        ):
            extra_tasks = []
            if slug == "emails":
                extra_tasks = ["--task-id", "EM-1=task-em1"]
            elif slug == "watcher":
                extra_tasks = ["--task-id", "JOB-1=task-job1"]
            r = self._run(
                [
                    "wire-bot",
                    "--slug",
                    slug,
                    "--project-id",
                    pid,
                    "--thread-id",
                    tid,
                    "--wwake-task-id",
                    ww_id,
                    *extra_tasks,
                ],
                use_workspace_launcher=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)

            secret_url = f"https://relay.example/secret-token-{slug}"
            r_sec = self._run(
                ["secret", "set-wake", "--bot", slug, "--stdin"], use_workspace_launcher=True, stdin_text=secret_url
            )
            self.assertEqual(r_sec.returncode, 0, r_sec.stderr)
            self.assertNotIn(secret_url, r_sec.stdout)
            self.assertNotIn(secret_url, r_sec.stderr)

        # Build matching synthetic T3 DB
        def _p(rel: str) -> str:
            parsed = botd.parse_task_file(self.root / rel)
            assert parsed["prompt"] is not None
            return parsed["prompt"]

        ww_sched = {
            "type": "webhook",
            "filters": [{"path": "body.wake", "op": "equals", "value": "now"}],
            "dedupe": {"replayKey": "{{body.attemptId}}"},
            "maxDeliveryAgeMinutes": 10,
        }
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
                {"thread_id": "th-watcher", "project_id": "proj-w", "title": "Watcher"},
            ],
            runs=[
                {"run_id": "r0", "thread_id": "th-router", "status": "completed"},
                {"run_id": "r1", "thread_id": "th-emails", "status": "completed"},
                {"run_id": "r2", "thread_id": "th-watcher", "status": "completed"},
            ],
            tasks=[
                {
                    "task_id": "task-w-router",
                    "title": "W-WAKE t3po wake",
                    "prompt": _p("router/tasks/W-WAKE.md"),
                    "schedule": ww_sched,
                    "thread_id": "th-router",
                    "thread_mode": "continue",
                },
                {
                    "task_id": "task-w-emails",
                    "title": "W-WAKE Emails wake",
                    "prompt": _p("emails/tasks/W-WAKE.md"),
                    "schedule": ww_sched,
                    "thread_id": "th-emails",
                    "thread_mode": "fresh_session",
                },
                {
                    "task_id": "task-em1",
                    "title": "EM-1 Emails triage",
                    "prompt": _p("emails/tasks/EM-1.md"),
                    "schedule": {"type": "fixed_time", "timeOfDay": "08:15", "weekdays": [1, 2, 3, 4, 5]},
                    "thread_id": "th-emails",
                    "thread_mode": "fresh_session",
                },
                {
                    "task_id": "task-w-watcher",
                    "title": "W-WAKE Watcher wake",
                    "prompt": _p("watcher/tasks/W-WAKE.md"),
                    "schedule": ww_sched,
                    "thread_id": "th-watcher",
                    "thread_mode": "fresh_session",
                },
                {
                    "task_id": "task-job1",
                    "title": "JOB-1 Watcher routine",
                    "prompt": _p("watcher/tasks/JOB-1.md"),
                    "schedule": {"type": "fixed_time", "timeOfDay": "09:00", "weekdays": [1, 2, 3, 4, 5]},
                    "thread_id": "th-watcher",
                    "thread_mode": "fresh_session",
                },
            ],
        )

        # 5. Sync idempotency & preservation of user edits
        user_note = "\n- (2026-06-01) User custom memory line\n"
        (self.root / "emails" / "memory.md").write_text(
            (self.root / "emails" / "memory.md").read_text(encoding="utf-8") + user_note,
            encoding="utf-8",
        )
        r_sync = self._run(["sync", "--dry-run", "--json"], use_workspace_launcher=True)
        self.assertEqual(r_sync.returncode, 0, r_sync.stderr)
        sc = json.loads(r_sync.stdout)["counts"]
        self.assertEqual(sc["created"] + sc["updated"], 0)
        self.assertIn("User custom memory line", (self.root / "emails" / "memory.md").read_text(encoding="utf-8"))

        # 6. Doctor must be 100% green!
        r_doc = self._run(["doctor", "--json"], use_workspace_launcher=True)
        self.assertEqual(r_doc.returncode, 0, r_doc.stdout + r_doc.stderr)
        doc = json.loads(r_doc.stdout)
        self.assertTrue(doc["ok"], doc["issues"])

        # 7. Bus send -> inbox -> ack -> dashboard -> digest-commit -> tracker -> upgrade
        r_send = self._run(
            [
                "bus",
                "send",
                "--from",
                "emails",
                "--to",
                "router",
                "--slug",
                "triaged",
                "--kind",
                "fyi",
                "--wake",
                "digest",
                "--headline",
                "4 emails archived, 1 starred",
                "--no-dispatch",
                "--json",
            ],
            use_workspace_launcher=True,
        )
        self.assertEqual(r_send.returncode, 0, r_send.stderr)
        msg_id = json.loads(r_send.stdout)["id"]

        r_dash = self._run(["dashboard", "--title", "t3po dashboard", "--json"], use_workspace_launcher=True)
        self.assertEqual(r_dash.returncode, 0, r_dash.stderr)
        self.assertTrue((self.root / "router" / "state" / "dashboard.html").is_file())

        r_dig = self._run(
            ["dashboard", "--title", "Morning digest", "--view", "digest", "--slot", "08:30", "--json"],
            use_workspace_launcher=True,
        )
        self.assertEqual(r_dig.returncode, 0, r_dig.stderr)
        self.assertTrue((self.root / "router" / "state" / "digest.html").is_file())

        r_com = self._run(
            ["bus", "digest-commit", "--slot", "2026-06-01 08:30", "--items", f"{msg_id}:1", "--json"],
            use_workspace_launcher=True,
        )
        self.assertEqual(r_com.returncode, 0, r_com.stderr)
        self.assertEqual(json.loads(r_com.stdout)["count"], 1)

        r_tr = self._run(
            [
                "tracker",
                "--input",
                str(self.root / "watcher" / "state" / "tracker.md"),
                "--output",
                str(self.root / "watcher" / "state" / "tracker.html"),
                "--title",
                "Watcher Tracker",
            ],
            use_workspace_launcher=True,
        )
        self.assertEqual(r_tr.returncode, 0, r_tr.stderr)
        self.assertTrue((self.root / "watcher" / "state" / "tracker.html").is_file())

        r_upg = self._run(["upgrade", "--json"], use_workspace_launcher=True)
        self.assertEqual(r_upg.returncode, 0, r_upg.stderr)
        self.assertTrue((self.root / "_archive" / "upgrades").is_dir())


if __name__ == "__main__":
    unittest.main()
