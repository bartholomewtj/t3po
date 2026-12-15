"""Characterization tests for dashboard.build_model sections and bus.send_message paths the other suites skip."""

from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
import unittest
from pathlib import Path
from typing import Any

import _helpers  # noqa: F401  # adds src/ to sys.path
from t3po import bus, dashboard, scaffold
from t3po.config import load_config, save_config

UTC = dt.timezone.utc
T = dt.datetime(2026, 6, 1, 13, 0, tzinfo=UTC)


def _workspace(tmp: str) -> Path:
    root = Path(tmp) / "ws"
    scaffold.init_workspace(root, owner_name="Alex", timezone="UTC", t3_env_id="env-abc")
    scaffold.add_bot(root, slug="emails", name="Emails", blueprint="emails", email_address="alex@example.com")
    scaffold.add_bot(root, slug="scout", name="Scout", blueprint="custom", role="Monitor feeds")
    scaffold.add_bot(root, slug="ledger", name="Ledger", blueprint="custom", role="Track spend")
    for slug, proj, th in (
        ("router", "proj-r", "th-router"),
        ("emails", "proj-e", "th-emails"),
        ("scout", "proj-s", "th-scout"),
        ("ledger", "proj-l", "th-ledger"),
    ):
        scaffold.wire_bot(root, slug=slug, project_id=proj, thread_id=th, task_updates={"W-WAKE": f"task-w-{slug}"})
    return root


class DashboardModelCharacterizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-dash-char-")
        self.root = _workspace(self.tmp.name)
        desk = self.root / "router" / "state" / "desk"
        desk.mkdir(parents=True, exist_ok=True)
        (desk / "scout.md").write_text(
            "# Desk: Scout\n\n_Updated: 2026-05-01_\n\n## Open requests\n- Waiting on feed owner\n\n"
            "## Last 7 days\n- (2026-05-01) Found 3 items.\n- (2026-05-02) framework re-read done\n\n"
            "## Links\n- https://feeds.example.com/list, [x](javascript:alert(1))\n",
            encoding="utf-8",
        )
        (desk / "ledger.md").write_text(
            "# Desk: Ledger\n\n_Updated: 2026-99-99_\n\n## Open requests\n- None\n", encoding="utf-8"
        )
        (desk / "emails.md").write_text("# Desk: Emails\n\n## Open requests\n- None\n", encoding="utf-8")
        out = Path(self.tmp.name)
        bus.record_settled("Emails, Scout", now=T, root=self.root, cwd=out)
        bus.send_message(
            from_bot="probe:health-gate",
            to_bot="router",
            slug="size-warn",
            wake="digest",
            headline="Workspace size 2 GB `deadbeefdeadbeefdead`",
            now=T,
            root=self.root,
            cwd=out,
            trusted_internal=True,
        )
        bus.send_message(
            from_bot="probe:uptime",
            to_bot="router",
            slug="up",
            wake="digest",
            headline="uptime fine",
            now=T,
            root=self.root,
            cwd=out,
            trusted_internal=True,
        )
        bus.probe_commit(
            probe_id="LG-1",
            bot="ledger",
            expected_cadence_min=60,
            status="ok",
            summary="balances ok",
            now=T - dt.timedelta(minutes=50),
            root=self.root,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _status(self, **over: Any) -> dict[str, Any]:
        st: dict[str, Any] = {
            "dbConnected": True,
            "bots": [
                {"folder": "Emails", "status": "idle", "pendingRequests": 2, "failedTasks": []},
                {"folder": "scout", "status": "idle", "failedTasks": [{"title": "SC weekly"}, "raw", {"title": None}]},
                {"folder": "ledger", "status": "weird"},
            ],
            "threadStatus": {"th-scout": "preparing", "th-ledger": "cancelled"},
            "sizeWarnings": ["Workspace size 2 GB `deadbeefdeadbeefdead`", "Memlog large", "", "Memlog large"],
            "failedTasks": [{"title": "Nightly", "lastRunError": "boom", "lastRunAt": "2026-06-01T03:00:00Z"}],
            "staleInboxes": [{"ageMinutes": 90, "bot": "scout", "id": "msg-1"}],
            "skippedProbes": ["SC-9", " "],
            "failedProbes": [
                {"probeId": "SC-2", "status": "error", "detail": "feed 404"},
                {"probeId": "SC-2", "status": "error"},
                {"probeId": "SC-9", "status": "error"},
            ],
            "workflows": {
                "paused": [{"workflow": "backup-check", "runId": "wf-1"}],
                "openAsks": [
                    {"runId": "wf-2", "title": "Prune?", "choices": ["A", "B"], "deadline": "2026-06-02T00:00:00Z"}
                ],
                "latest": [
                    {"runId": "a", "workflow": "w1", "status": "SKIPPED", "endedAt": "2026-06-01T12:00:00Z"},
                    {"runId": "b", "workflow": "w2", "status": "waiting"},
                    {"runId": "c", "workflow": "w3", "status": "stopped"},
                    {"runId": "d", "workflow": "w4", "status": None},
                    {"runId": "e", "workflow": "w5", "status": "exploded"},
                ],
            },
        }
        st.update(over)
        return st

    def test_alerts_order_keys_probe_dedupe_and_skip(self) -> None:
        m = dashboard.build_model(self.root, status_data=self._status(), now=T)
        self.assertEqual(
            m["alerts"],
            [
                "Workflow paused: backup-check (failed step)",
                "Task failed: Nightly (boom)",
                "Stale bus item (90m): scout/msg-1",
                "Probe SC-2: feed 404",
            ],
        )
        self.assertEqual(
            m["_alertKeys"],
            [
                "Workflow paused: backup-check@wf-1",
                "Task failed: Nightly@2026-06-01T03:00:00Z",
                "Stale bus item: scout/msg-1",
                "Probe SC-2: error",
            ],
        )

    def test_alerts_capped_at_six_with_status_and_bus_errors_first(self) -> None:
        st = self._status(dbConnected=False, busError="bus broke")
        m = dashboard.build_model(self.root, status_data=st, now=T)
        self.assertEqual(len(m["alerts"]), 6)
        self.assertTrue(m["alerts"][0].startswith("T3 database missing or unreadable"))
        self.assertEqual(m["alerts"][1], "bus broke")
        self.assertEqual(m["_alertKeys"][1], "Bus database unreadable")
        none = dashboard.build_model(self.root, status_data={"dbConnected": None}, now=T)
        self.assertEqual(none["alerts"], ["No botd status found yet: run `t3po botd status`"])

    def test_bus_rows_route_to_settled_maintenance_and_system_updates(self) -> None:
        m = dashboard.build_model(self.root, status_data=self._status(), now=T)
        self.assertEqual(m["_settled"], ["Emails", "Scout"])
        self.assertEqual(m["maintenance"], ["Workspace size 2 GB", "Memlog large"])
        self.assertEqual(m["systemUpdates"], ["probe:uptime: uptime fine"])
        self.assertEqual(len(m["_busDigestItems"]), 3)

    def test_tiles_state_order_probe_line_desk_staleness_and_links(self) -> None:
        m = dashboard.build_model(self.root, status_data=self._status(), now=T)
        tiles = {x["id"]: x for x in m["tiles"]}
        self.assertEqual([x["id"] for x in m["tiles"]], ["emails", "scout", "ledger"])
        self.assertEqual((tiles["emails"]["state"], tiles["emails"]["run"]), ("needs-you", "idle"))
        self.assertEqual((tiles["scout"]["state"], tiles["scout"]["failedTasks"]), ("running", 3))
        self.assertEqual(tiles["scout"]["_failed"], ["SC weekly", "raw", "untitled task"])
        self.assertEqual((tiles["ledger"]["state"], tiles["ledger"]["stateLabel"]), ("idle", "Idle"))
        self.assertEqual(tiles["ledger"]["latest"], "probe LG-1 (ok 12:10): balances ok")
        self.assertEqual(tiles["scout"]["latest"], "(2026-05-01) Found 3 items.")
        self.assertEqual(tiles["scout"]["open"], ["Waiting on feed owner"])
        self.assertEqual(tiles["emails"]["latest"], "No report yet.")
        self.assertEqual((tiles["scout"]["deskUpdated"], tiles["scout"]["deskStale"]), ("2026-05-01", True))
        self.assertEqual((tiles["ledger"]["deskUpdated"], tiles["ledger"]["deskStale"]), ("2026-99-99", True))
        self.assertEqual((tiles["emails"]["deskUpdated"], tiles["emails"]["deskStale"]), ("?", False))
        self.assertEqual(
            [lk["label"] for lk in tiles["scout"]["links"]],
            ["Open thread", "feeds.example.com"],
        )
        todo = [x for x in m["actionTodos"] if x["sources"] == ["Emails"]]
        self.assertEqual(len(todo), 1)
        self.assertEqual(todo[0]["do"], "Pending prompt in Emails thread")

    def test_workflow_runs_badges_and_asks(self) -> None:
        m = dashboard.build_model(self.root, status_data=self._status(), now=T)
        self.assertEqual(
            [(w["status"], w["badgeClass"], w["badgeLabel"]) for w in m["workflowRuns"]],
            [
                ("skipped", "ok", "0-tok OK"),
                ("waiting", "warn", "Needs you"),
                ("stopped", "", "Stopped"),
                ("unknown", "", "unknown"),
                ("exploded", "", "exploded"),
            ],
        )
        self.assertEqual(len(m["workflowAsks"]), 1)
        ask = m["workflowAsks"][0]
        self.assertEqual((ask["title"], ask["choices"], ask["_due"]), ("Prune?", "A / B", "2026-06-02"))
        bad = dashboard.build_model(self.root, status_data=self._status(workflows="nope"), now=T)
        self.assertEqual((bad["workflowRuns"], bad["workflowAsks"]), ([], []))

    def test_unreadable_status_file_and_bus_fall_back_to_alerts(self) -> None:
        sf = Path(self.tmp.name) / "status.json"
        sf.write_text("{not json", encoding="utf-8")
        bus.db_path(self.root).unlink()
        bus.db_path(self.root).write_bytes(b"not a database" * 64)
        m = dashboard.build_model(self.root, status_file=sf, now=T)
        self.assertEqual(
            m["alerts"],
            ["No botd status found yet: run `t3po botd status`", "Bus database unreadable (DatabaseError)"],
        )
        self.assertEqual(m["_busDigestItems"], [])


class SendMessageCharacterizationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-send-char-")
        self.root = _workspace(self.tmp.name)
        self.out = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _send(self, **kw: Any) -> dict[str, Any]:
        kw.setdefault("root", self.root)
        kw.setdefault("now", T)
        kw.setdefault("cwd", self.out)
        return bus.send_message(**kw)

    def _row(self, msg_id: str) -> sqlite3.Row:
        c = bus.connect(bus.db_path(self.root))
        assert c is not None
        try:
            return c.execute("SELECT * FROM messages WHERE id = ?", (msg_id,)).fetchone()
        finally:
            c.close()

    def test_now_wake_not_before_coalescing_by_scheduler_mode(self) -> None:
        a = self._send(from_bot="emails", to_bot="scout", slug="a", kind="task")
        self.assertEqual(a["not_before"], "2026-06-01T13:01:00Z")
        b = self._send(from_bot="emails", to_bot="scout", slug="b", kind="task", priority="urgent")
        self.assertEqual(b["not_before"], "2026-06-01T13:00:00Z")
        cfg = load_config(self.root)
        cfg.setdefault("scheduler", {})["mode"] = "t3-only"
        save_config(self.root, cfg)
        c = self._send(from_bot="emails", to_bot="scout", slug="c", kind="task")
        self.assertEqual(c["not_before"], "2026-06-01T13:00:00Z")
        cfg["scheduler"]["mode"] = "os"
        cfg.setdefault("admission", {})["coalesce_normal_sec"] = 300
        save_config(self.root, cfg)
        d = self._send(from_bot="emails", to_bot="scout", slug="d", kind="task")
        self.assertEqual(d["not_before"], "2026-06-01T13:05:00Z")
        e = self._send(from_bot="emails", to_bot="scout", slug="e", not_before="2026-06-01T15:00:00+02:00")
        self.assertEqual((e["wake"], e["not_before"]), ("passive", "2026-06-01T13:00:00Z"))

    def test_dedupe_merge_keeps_highest_rank_and_earliest_not_before(self) -> None:
        first = self._send(
            from_bot="scout", to_bot="router", slug="dd", dedupe_key="k", headline="first", body="b1", wake="digest"
        )
        second = self._send(
            from_bot="scout",
            to_bot="router",
            slug="dd",
            dedupe_key=" k ",
            body="b2",
            priority="urgent",
            kind="alert",
            needs_owner=True,
            deadline_at="2026-06-09T10:00:00+10:00",
        )
        self.assertEqual(
            second,
            {
                "id": first["id"],
                "revision": 2,
                "deduped": True,
                "from": "scout",
                "to": "router",
                "kind": "alert",
                "wake": "now",
                "priority": "urgent",
                "not_before": "2026-06-01T13:00:00Z",
            },
        )
        third = self._send(
            from_bot="scout",
            to_bot="router",
            slug="dd",
            dedupe_key="k",
            body="b3",
            priority="low",
            wake="passive",
            not_before="2026-05-01T00:00:00Z",
        )
        self.assertEqual(
            (third["revision"], third["kind"], third["wake"], third["priority"]), (3, "alert", "now", "urgent")
        )
        self.assertEqual(third["not_before"], "2026-05-01T00:00:00Z")
        row = self._row(first["id"])
        self.assertEqual((row["headline"], row["body"], row["needs_owner"]), ("first", "b3", 1))
        self.assertEqual(row["deadline_at"], "2026-06-09T00:00:00Z")

    def test_caller_owned_connection_is_not_committed_by_send(self) -> None:
        c = bus.connect(bus.db_path(self.root))
        assert c is not None
        try:
            c.execute("BEGIN IMMEDIATE")
            res = self._send(from_bot="emails", to_bot="router", slug="ext", conn=c)
            self.assertIsNotNone(c.execute("SELECT 1 FROM messages WHERE id = ?", (res["id"],)).fetchone())
            c.execute("ROLLBACK")
        finally:
            c.close()
        self.assertIsNone(self._row(res["id"]))

    def test_passive_send_refreshes_recipient_snapshot_only_when_asked(self) -> None:
        journal = self.root / "scout" / "state" / "journal-auto.md"
        self._send(from_bot="router", to_bot="scout", slug="quiet", refresh_snapshot=False)
        self.assertNotIn("router-to-scout-quiet", journal.read_text(encoding="utf-8") if journal.exists() else "")
        self._send(from_bot="router", to_bot="scout", slug="note")
        self.assertIn("router-to-scout-note", journal.read_text(encoding="utf-8"))
        self.assertIn("router-to-scout-quiet", journal.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
