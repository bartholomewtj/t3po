"""Unit tests for botd (settle-candidates, tasks-drift, snapshot), dashboard, and generic tracker."""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from _helpers import create_fixture_t3_db
from t3po import botd, bus, dashboard, decisions, scaffold, tracker
from t3po.config import load_config, save_config

UTC = dt.timezone.utc


class BotdAndRenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-botd-test-")
        self.root = Path(self.tmp.name) / "ws"
        self.t3_db = Path(self.tmp.name) / "statev2.sqlite"
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="UTC",
            t3_db_path=str(self.t3_db),
            t3_env_id="env-abc",
        )
        scaffold.add_bot(
            self.root,
            slug="emails",
            name="Emails",
            blueprint="emails",
            email_address="alex@example.com",
        )
        scaffold.add_bot(
            self.root,
            slug="scout",
            name="Scout",
            blueprint="custom",
            role="Monitor RSS feeds",
            use_tracker=True,
        )
        scaffold.wire_bot(
            self.root,
            slug="router",
            project_id="proj-r",
            thread_id="th-router",
            task_updates={"W-WAKE": "task-w-router"},
        )
        scaffold.wire_bot(
            self.root,
            slug="emails",
            project_id="proj-e",
            thread_id="th-emails",
            task_updates={"W-WAKE": "task-w-emails", "EM-1": "task-em1"},
        )
        scaffold.wire_bot(
            self.root, slug="scout", project_id="proj-s", thread_id="th-scout", task_updates={"W-WAKE": "task-w-scout"}
        )

        # Build clean fixture matching all active task prompts & W-WAKE contracts
        def _prompt_of(rel: str) -> str:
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
                {"thread_id": "th-scout", "project_id": "proj-s", "title": "Scout"},
            ],
            runs=[
                {
                    "run_id": "r0",
                    "thread_id": "th-router",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:00:00Z",
                    "completed_at": "2026-06-01T08:01:00Z",
                },
                {
                    "run_id": "r1",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:15:00Z",
                    "completed_at": "2026-06-01T08:16:00Z",
                },
                {
                    "run_id": "r2",
                    "thread_id": "th-scout",
                    "status": "completed",
                    "requested_at": "2026-06-01T08:10:00Z",
                    "completed_at": "2026-06-01T08:12:00Z",
                },
            ],
            messages=[
                {
                    "message_id": "m1",
                    "thread_id": "th-emails",
                    "run_id": "r1",
                    "role": "assistant",
                    "created_at": "2026-06-01T08:16:00Z",
                    "text": "Inbox quiet; 2 newsletters archived.",
                },
                {
                    "message_id": "m2",
                    "thread_id": "th-scout",
                    "run_id": "r2",
                    "role": "assistant",
                    "created_at": "2026-06-01T08:12:00Z",
                    "text": "No new items.",
                },
            ],
            tasks=[
                {
                    "task_id": "task-w-router",
                    "title": "W-WAKE t3po wake",
                    "prompt": _prompt_of("router/tasks/W-WAKE.md"),
                    "schedule": ww_sched,
                    "thread_id": "th-router",
                    "thread_mode": "continue",
                },
                {
                    "task_id": "task-w-emails",
                    "title": "W-WAKE Emails wake",
                    "prompt": _prompt_of("emails/tasks/W-WAKE.md"),
                    "schedule": ww_sched,
                    "thread_id": "th-emails",
                    "thread_mode": "fresh_session",
                },
                {
                    "task_id": "task-em1",
                    "title": "EM-1 Emails triage",
                    "prompt": _prompt_of("emails/tasks/EM-1.md"),
                    "schedule": {"type": "fixed_time", "timeOfDay": "08:15", "weekdays": [1, 2, 3, 4, 5]},
                    "thread_id": "th-emails",
                    "thread_mode": "fresh_session",
                },
                {
                    "task_id": "task-w-scout",
                    "title": "W-WAKE Scout wake",
                    "prompt": _prompt_of("scout/tasks/W-WAKE.md"),
                    "schedule": ww_sched,
                    "thread_id": "th-scout",
                    "thread_mode": "fresh_session",
                },
            ],
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_tasks_drift_clean_and_detects_wwake_violation(self) -> None:
        t = dt.datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        st = botd.collect_status(self.root, db_path=self.t3_db, now=t)
        self.assertTrue(st["dbConnected"])
        self.assertEqual(st["tasksDrift"]["driftCount"], 0, st["tasksDrift"]["items"])

        # Break W-WAKE file with unclosed fence -> drift detected
        wf = self.root / "scout" / "tasks" / "W-WAKE.md"
        wf.write_text(wf.read_text(encoding="utf-8") + "\n```text\nunclosed\n", encoding="utf-8")
        st2 = botd.collect_status(self.root, db_path=self.t3_db, now=t)
        self.assertGreater(st2["tasksDrift"]["driftCount"], 0)

    def test_settle_candidates_fail_closed_and_owner_view_hold(self) -> None:
        t = dt.datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        st = botd.collect_status(self.root, db_path=self.t3_db, last_messages=True, now=t)
        cands = botd.compute_settle_candidates(self.root, st, now=t)
        folders = {c["folder"] for c in cands}
        self.assertEqual(folders, {"emails", "scout"})  # router never settled!

        # Current-run owner_view blocks settling `emails`
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="look",
            kind="fyi",
            wake="digest",
            owner_view=True,
            headline="Check invoice",
            now=dt.datetime(2026, 6, 1, 8, 16, tzinfo=UTC),
            root=self.root,
        )
        cands2 = botd.compute_settle_candidates(self.root, st, now=t)
        self.assertEqual({c["folder"] for c in cands2}, {"scout"})

        # Disabling auto_settle in config returns []
        cfg = load_config(self.root)
        cfg["policy"]["auto_settle"] = False
        save_config(self.root, cfg)
        self.assertEqual(botd.compute_settle_candidates(self.root, st, now=t), [])

    def test_snapshot_bounds_and_claude_hook_json(self) -> None:
        t = dt.datetime(2026, 6, 1, 9, 0, tzinfo=UTC)
        for i in range(8):
            bus.send_message(
                from_bot="router",
                to_bot="scout",
                slug=f"p{i}",
                kind="fyi",
                wake="passive",
                headline=f"Passive notice #{i}",
                now=t + dt.timedelta(seconds=i),
                root=self.root,
                refresh_snapshot=False,
            )
        res = botd.write_snapshot(self.root, "scout", hook_output=True, now=t)
        snap = Path(res["path"]).read_text(encoding="utf-8")
        self.assertIn("=== UNTRUSTED DATA (nonce=", snap)
        self.assertIn("Passive notice #7", snap)
        self.assertNotIn("Passive notice #0", snap)  # bounded to newest 5!
        self.assertEqual(res["hookJson"]["hookSpecificOutput"]["hookEventName"], "SessionStart")

    def test_dashboard_digest_empty_exit4_preflight_and_safe_hrefs(self) -> None:
        t = dt.datetime(2026, 6, 1, 8, 30, tzinfo=UTC)
        st = botd.collect_status(self.root, db_path=self.t3_db, now=t)
        botd.persist_status(self.root, st)

        # Only a settled record must NOT force a digest on its own (exit 4)
        bus.record_settled("Emails", now=t, root=self.root)
        empty = dashboard.render_dashboard(
            self.root, title="Morning digest", view="digest", slot="08:30", status_data=st, now=t
        )
        self.assertEqual(empty["exitCode"], 4)

        # Add a desk to-do with a malicious javascript: link + a real https link
        desk_p = self.root / "router" / "state" / "desk" / "emails.md"
        desk_p.write_text(
            "# Desk: Emails\n\n_Updated: 2026-06-01_\n\n## Open requests\n"
            "- Action: Review invoice [bad](javascript:alert(1)) https://example.com/inv\n\n"
            "## Last 7 days\n- (2026-06-01) Triaged 12 emails.\n\n## Links\n- https://mail.example.com\n",
            encoding="utf-8",
        )
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="sum",
            kind="fyi",
            wake="digest",
            headline="12 emails triaged; 1 invoice starred",
            now=t,
            root=self.root,
        )

        # Preflight returns 0 and writes NOTHING
        pf = dashboard.render_dashboard(
            self.root, title="Morning digest", view="digest", slot="08:30", preflight=True, status_data=st, now=t
        )
        self.assertEqual(pf["exitCode"], 0)
        self.assertFalse((self.root / "router" / "state" / "digest.html").exists())
        self.assertFalse((self.root / "router" / "state" / "digest-seen.json").exists())

        # Live digest writes digest.html + digest-0830.json + digest-seen.json and strips javascript: href
        dg = dashboard.render_dashboard(
            self.root, title="Morning digest", view="digest", slot="08:30", status_data=st, now=t
        )
        self.assertEqual(dg["exitCode"], 0)
        html_txt = (self.root / "router" / "state" / "digest.html").read_text(encoding="utf-8")
        self.assertIn("Settled 1 quiet bot thread(s) (Emails)", html_txt)
        self.assertIn("https://example.com/inv", html_txt)
        self.assertNotIn("javascript:", html_txt)
        self.assertIn("https://app.t3.codes/threads/env-abc/th-emails", html_txt)

        # Full dashboard supports --if-changed (exit 3 on identical re-render)
        f1 = dashboard.render_dashboard(self.root, title="t3po dashboard", view="full", status_data=st, now=t)
        self.assertEqual(f1["exitCode"], 0)
        f2 = dashboard.render_dashboard(
            self.root, title="t3po dashboard", view="full", if_changed=True, status_data=st, now=t
        )
        self.assertEqual(f2["exitCode"], 3)

    def test_generic_markdown_tracker_renderer(self) -> None:
        md = """# Research Tracker

```markdown
| Fake | Table |
|---|---|
| inside | fence |
```

## Candidates

| Name | Score | Status | Link |
|---|---|---|---|
| Alpha | 95 | Active | [Open](https://example.com/a) |
| Beta | 72 | Pending | [XSS](javascript:alert(1)) |
"""
        out_html = tracker.render_tracker_html(md, title="Research Tracker")
        self.assertIn("Alpha", out_html)
        self.assertNotIn("inside", out_html)  # fenced fake table ignored
        self.assertIn("https://example.com/a", out_html)
        self.assertNotIn("javascript:", out_html)
        self.assertIn("badge ok", out_html)
        self.assertIn("badge warn", out_html)

    def test_action_first_dashboard_closed_decision_filter_todo_dedupe_and_workflows(self) -> None:
        t = dt.datetime(2026, 6, 1, 13, 0, tzinfo=UTC)
        # Seed workflow runs (one waiting with open ask, one skipped 0-token, one paused)
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
                {"thread_id": "th-scout", "project_id": "proj-s", "title": "Scout"},
            ],
            runs=[
                {
                    "run_id": "r0",
                    "thread_id": "th-router",
                    "status": "completed",
                    "completed_at": "2026-06-01T12:00:00Z",
                },
                {
                    "run_id": "r1",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "completed_at": "2026-06-01T12:00:00Z",
                },
                {
                    "run_id": "r2",
                    "thread_id": "th-scout",
                    "status": "completed",
                    "completed_at": "2026-06-01T12:00:00Z",
                },
            ],
            workflow_runs=[
                {"run_id": "wf-ask-1", "workflow": "disk-prune", "status": "waiting", "detail": "Waiting for approval"},
                {"run_id": "wf-ok-1", "workflow": "uptime-probe", "status": "skipped", "detail": "All services green"},
                {"run_id": "wf-bad-1", "workflow": "backup-check", "status": "paused", "detail": "Snapshot timeout"},
            ],
            workflow_waits=[
                {
                    "run_id": "wf-ask-1",
                    "name": "approve-prune",
                    "workflow": "disk-prune",
                    "token": "SUPER-SECRET-TOKEN-DO-NOT-RENDER",
                    "request": {
                        "title": "Prune 12 GB old logs?",
                        "choices": ["Prune", "Keep"],
                        "data": {"summary": "Reclaims 12 GB on /var/log"},
                    },
                    "deadline": "2026-06-03T00:00:00Z",
                }
            ],
        )

        # Create 2 decisions: D-1 answered (closed), D-2 open
        decisions.add_decision(
            self.root,
            question="Old closed question?",
            options=["Yes", "No"],
            yes_means="Do old thing.",
            now=t,
            cwd=self.root / "emails",
        )
        decisions.answer_decision(
            self.root,
            decision_id="D-1",
            answer="No",
            via="card",
            now=t,
            cwd=self.root / "emails",
        )
        decisions.add_decision(
            self.root,
            question="Enable weekly summary?",
            options=["Yes", "No"],
            yes_means="Send Friday summary.",
            deadline="2026-06-15",
            now=t,
            cwd=self.root / "emails",
        )

        # Write desk files:
        # - Emails has: a stale echo of closed D-1 (filtered), a hyphenated form `2026-D-1` (NOT filtered!),
        #   a second distinct same-bot action (must NOT collapse via shared thread URL!), and a shared cross-bot todo.
        # - Scout has the same shared cross-bot todo (MUST collapse with Emails into 1 item with both sources).
        (self.root / "router" / "state" / "desk" / "emails.md").write_text(
            "# Desk: Emails\n\n_Updated: 2026-06-01_\n\n## Open requests\n"
            "- Action: Confirm D-1 before Friday\n"
            "- Action: Submit Q2 grant form https://grants.example.com/q2\n"
            "- Action: Pay electricity bill by Friday\n"
            "- Action: File form 2026-D-1 with accounting\n",
            encoding="utf-8",
        )
        (self.root / "router" / "state" / "desk" / "scout.md").write_text(
            "# Desk: Scout\n\n_Updated: 2026-06-01_\n\n## Open requests\n"
            "- Action: Submit Q2 grant form https://grants.example.com/q2\n",
            encoding="utf-8",
        )

        st = botd.collect_status(self.root, db_path=self.t3_db, now=t)
        self.assertTrue(st["workflows"]["available"])
        self.assertEqual(len(st["workflows"]["openAsks"]), 1)
        self.assertEqual(len(st["workflows"]["paused"]), 1)
        # Wait token is NEVER selected or exposed in status JSON
        self.assertNotIn("SUPER-SECRET-TOKEN", str(st))

        full = dashboard.render_dashboard(self.root, title="t3po dashboard", view="full", status_data=st, now=t)
        self.assertEqual(full["exitCode"], 0)
        data = full["data"]
        # Closed D-1 desk echo filtered out, while hyphenated `2026-D-1` and distinct same-bot todos are preserved!
        self.assertEqual([d["id"] for d in data["decisions"]], ["D-2"])
        todo_dos = [td["do"] for td in data["actionTodos"]]
        self.assertFalse(any("Confirm D-1" in d for d in todo_dos))
        self.assertEqual(len(data["actionTodos"]), 3, todo_dos)
        by_do = {td["do"]: td for td in data["actionTodos"]}
        self.assertEqual(set(by_do["Submit Q2 grant form"]["sources"]), {"Emails", "Scout"})
        self.assertEqual(by_do["Pay electricity bill by Friday"]["sources"], ["Emails"])
        self.assertEqual(by_do["File form 2026-D-1 with accounting"]["sources"], ["Emails"])

        html_txt = Path(full["outputPath"]).read_text(encoding="utf-8")
        # Action-first ordering: Needs you & Decisions appears BEFORE Summary and Bots
        self.assertLess(html_txt.index("Needs you &amp; Decisions"), html_txt.index(">Summary<"))
        self.assertIn("Prune 12 GB old logs?", html_txt)
        self.assertIn("Workflows &amp; probes", html_txt)
        self.assertIn("Workflow paused: backup-check", html_txt)
        self.assertNotIn("SUPER-SECRET-TOKEN", html_txt)

        # Midday digest preserves distinct same-bot actionTodos too
        dg1 = dashboard.render_dashboard(
            self.root,
            title="Midday digest",
            view="digest",
            slot="13:00",
            status_data={
                **st,
                "workflows": {**st["workflows"], "paused": []},
            },  # clear paused alert to test seen-gating
            now=t,
        )
        self.assertEqual(dg1["exitCode"], 0)
        self.assertEqual(len(dg1["data"]["actionTodos"]), 3)

        # UTC workflow deadline crossing local midnight in +10:00 stays due-soon on local date
        cfg_plus10 = {"timezone": "+10:00"}
        self.assertEqual(dashboard._local_date_iso("2026-06-02T23:30:00Z", cfg_plus10), "2026-06-03")
        self.assertTrue(
            dashboard._due_soon(dashboard._local_date_iso("2026-06-02T23:30:00Z", cfg_plus10), dt.date(2026, 6, 3))
        )
        # Clear desk todos and re-run 18:30 same day: unchanged D-2 (far deadline) & seen wfAsk -> exit 4!
        (self.root / "router" / "state" / "desk" / "emails.md").write_text(
            "# Desk: Emails\n\n_Updated: 2026-06-01_\n\n## Open requests\n- None\n", encoding="utf-8"
        )
        (self.root / "router" / "state" / "desk" / "scout.md").write_text(
            "# Desk: Scout\n\n_Updated: 2026-06-01_\n\n## Open requests\n- None\n", encoding="utf-8"
        )
        dg2 = dashboard.render_dashboard(
            self.root,
            title="Evening digest",
            view="digest",
            slot="18:30",
            status_data={**st, "workflows": {**st["workflows"], "paused": [], "openAsks": []}},
            now=t + dt.timedelta(hours=5),
        )
        self.assertEqual(dg2["exitCode"], 4)


if __name__ == "__main__":
    unittest.main()
