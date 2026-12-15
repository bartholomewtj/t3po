"""Characterization tests for dispatch admission paths and probe heartbeat checks not covered elsewhere."""

from __future__ import annotations

import datetime as dt
import json
import unittest
from typing import Any

import test_dispatch as td
from t3po import bus, dispatch, platform_ops
from t3po.core import fmt_iso, fmt_utc

UTC = dt.timezone.utc
T = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)


class DispatchAdmissionTests(unittest.TestCase):
    def setUp(self) -> None:
        # Same isolated workspace as the main dispatch tests: router + emails bots, wired, with wake URLs.
        td.DispatchTests.setUp(self)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _send(self, slug: str, *, to_bot: str = "emails", **kw: Any) -> dict[str, Any]:
        return bus.send_message(
            from_bot="router" if to_bot != "router" else "emails",
            to_bot=to_bot,
            slug=slug,
            kind="task",
            wake="now",
            not_before=fmt_iso(T),
            now=T,
            root=self.root,
            **kw,
        )

    def _dispatch(self, **kw: Any) -> dict[str, Any]:
        args: dict[str, Any] = {
            "only_bot": "emails",
            "now": T,
            "root": self.root,
            "t3_db": self.t3_db,
            "sdir": self.secrets,
            "mem_fn": td.GOOD_MEM,
            "t3_alive_fn": lambda: True,
            "post_fn": lambda u, p: ("ok", "200"),
        }
        args.update(kw)
        return dispatch.dispatch_once(**args)

    def _wake_log(self) -> list[tuple[str, str, str, str]]:
        c = bus.connect(bus.db_path(self.root), readonly=True)
        assert c is not None
        try:
            rows = c.execute("SELECT bot, urgency, outcome, detail FROM wake_log ORDER BY id ASC").fetchall()
        finally:
            c.close()
        return [(r["bot"], r["urgency"], r["outcome"], r["detail"]) for r in rows]

    def _message(self, msg_id: str) -> dict[str, Any]:
        c = bus.connect(bus.db_path(self.root), readonly=True)
        assert c is not None
        try:
            row = c.execute(
                "SELECT status, wake_attempts, not_before, claim_token FROM messages WHERE id = ?", (msg_id,)
            ).fetchone()
        finally:
            c.close()
        return dict(row)

    def test_unreadable_memory_defers_normal_wake_with_distinct_log_detail(self) -> None:
        m = self._send("mem-none")
        res = self._dispatch(mem_fn=lambda: None)
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["sent"], [])
        self.assertEqual(res["deferred"], [{"bot": "emails", "outcome": "deferred_ram", "detail": "memory unreadable"}])
        self.assertEqual(
            self._wake_log(), [("emails", "normal", "deferred_ram", "memory unreadable (fail conservative)")]
        )
        self.assertEqual(self._message(m["id"])["status"], "pending")

    def test_normal_ram_ceiling_and_dry_run_writes_nothing(self) -> None:
        self._send("mem-high")
        dry = self._dispatch(mem_fn=td.HIGH_MEM, dry_run=True)
        self.assertEqual(dry["deferred"][0]["outcome"], "deferred_ram")
        self.assertEqual(self._wake_log(), [])
        res = self._dispatch(mem_fn=td.HIGH_MEM)
        detail = "commit=0.900 free=1.80GB"
        self.assertEqual(res["deferred"], [{"bot": "emails", "outcome": "deferred_ram", "detail": detail}])
        self.assertEqual(self._wake_log(), [("emails", "normal", "deferred_ram", detail)])

    def test_urgent_emergency_ram_ceiling_detail(self) -> None:
        self._send("urgent-crit", priority="urgent")
        res = self._dispatch(mem_fn=td.CRIT_MEM)
        detail = "emergency RAM ceiling commit=0.960 free=0.80GB"
        self.assertEqual(res["deferred"], [{"bot": "emails", "outcome": "deferred_ram", "detail": detail}])
        self.assertEqual(self._wake_log(), [("emails", "urgent", "deferred_ram", detail)])

    def test_missing_wake_url_defers_without_claiming(self) -> None:
        platform_ops.secret_wake_path("emails", self.secrets).unlink()
        m = self._send("no-url")
        posted: list[Any] = []
        res = self._dispatch(post_fn=lambda u, p: (posted.append(p), ("ok", "200"))[1])
        self.assertEqual(res["deferred"], [{"bot": "emails", "outcome": "no_url", "detail": "missing wake-emails-url"}])
        self.assertEqual(posted, [])
        self.assertEqual(self._wake_log(), [("emails", "normal", "no_url", "missing wake-emails-url")])
        msg = self._message(m["id"])
        self.assertEqual((msg["status"], msg["wake_attempts"]), ("pending", 0))

    def test_rejected_post_requeues_with_backoff_and_releases_reservation(self) -> None:
        m = self._send("rejected")
        res = self._dispatch(post_fn=lambda u, p: ("rejected", "http 500"))
        self.assertEqual(res["sent"], [])
        self.assertEqual(res["deferred"], [{"bot": "emails", "outcome": "failed", "detail": "http 500"}])
        self.assertEqual(self._wake_log(), [("emails", "normal", "failed", "http 500")])
        msg = self._message(m["id"])
        self.assertEqual(msg["status"], "pending")
        self.assertEqual(msg["wake_attempts"], 1)
        self.assertIsNone(msg["claim_token"])
        self.assertEqual(msg["not_before"], fmt_utc(T + dt.timedelta(minutes=dispatch.FAIL_BACKOFF_MIN[0])))
        c = bus.connect(bus.db_path(self.root), readonly=True)
        assert c is not None
        try:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM wake_reservations").fetchone()[0], 0)
        finally:
            c.close()

    def test_successful_post_claims_rows_and_records_sent(self) -> None:
        m = self._send("ok-1")
        payloads: list[dict[str, Any]] = []
        res = self._dispatch(post_fn=lambda u, p: (payloads.append(p), ("ok", "202"))[1])
        self.assertEqual(res["sent"], [{"bot": "emails", "urgency": "normal", "count": 1, "outcome": "sent_200"}])
        self.assertEqual(self._wake_log(), [("emails", "normal", "sent_200", "count=1")])
        msg = self._message(m["id"])
        self.assertEqual((msg["status"], msg["wake_attempts"]), ("woken", 1))
        self.assertEqual(msg["claim_token"], payloads[0]["attemptId"])
        c = bus.connect(bus.db_path(self.root), readonly=True)
        assert c is not None
        try:
            row = c.execute("SELECT bot, attempt_id, urgency, http_status FROM wake_reservations").fetchone()
        finally:
            c.close()
        self.assertEqual(tuple(row), ("emails", payloads[0]["attemptId"], "normal", "202"))

    def test_reservation_error_rolls_back_and_propagates(self) -> None:
        m = self._send("boom")

        def bad_mem() -> dict[str, float]:
            raise RuntimeError("probe failure")

        with self.assertRaises(RuntimeError):
            self._dispatch(mem_fn=bad_mem)
        self.assertEqual(self._wake_log(), [])
        msg = self._message(m["id"])
        self.assertEqual((msg["status"], msg["wake_attempts"]), ("pending", 0))


class ProbeHeartbeatTests(unittest.TestCase):
    def setUp(self) -> None:
        td.DispatchTests.setUp(self)  # type: ignore[arg-type]
        bus.probe_commit(
            probe_id="digest-gate",
            bot="router",
            expected_cadence_min=60,
            status="ok",
            summary="fine",
            now=T,
            root=self.root,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_missing_expected_probe_respects_grace_and_skip(self) -> None:
        exp = self.root / "router" / "state" / "expected-probes.json"
        exp.write_text(
            json.dumps(
                [
                    {"probeId": "never-ran", "bot": "emails"},
                    {"probeId": "in-grace", "graceUntil": fmt_iso(T + dt.timedelta(hours=1))},
                    {"probeId": "skipped"},
                    {"probeId": "digest-gate"},
                    "not-a-dict",
                ]
            ),
            encoding="utf-8",
        )
        probs = dispatch.check_probe_heartbeats(
            self.root, T + dt.timedelta(minutes=5), schtasks_fn=lambda: [], skip_probe_ids=("skipped",)
        )
        self.assertEqual(
            probs,
            [
                {
                    "probeId": "never-ran",
                    "bot": "emails",
                    "status": "missing",
                    "detail": "configured probe has never recorded a heartbeat in probe_state",
                }
            ],
        )

    def test_stale_probe_row_and_os_scheduler_states(self) -> None:
        later = T + dt.timedelta(minutes=200)
        tasks = [
            {"taskName": "t3po-health", "state": "Disabled", "lastTaskResult": 0},
            {"taskName": "t3po-digest", "state": "Ready", "lastTaskResult": 5},
            {"taskName": "t3po-dispatch", "state": "Ready", "lastTaskResult": 0, "lastRunTime": fmt_iso(T)},
            {"taskName": "t3po-ok", "state": "Ready", "lastTaskResult": 267011},
            "ignored",
        ]
        probs = dispatch.check_probe_heartbeats(self.root, later, schtasks_fn=lambda: tasks)
        self.assertEqual(
            probs,
            [
                {
                    "probeId": "digest-gate",
                    "bot": "router",
                    "status": "stale",
                    "detail": "last run 200m ago (cadence 60m)",
                },
                {
                    "probeId": "t3po-health",
                    "bot": "router",
                    "status": "error",
                    "detail": "OS scheduler state=disabled lastResult=0",
                },
                {
                    "probeId": "t3po-digest",
                    "bot": "router",
                    "status": "error",
                    "detail": "OS scheduler state=ready lastResult=5",
                },
                {
                    "probeId": "t3po-dispatch",
                    "bot": "router",
                    "status": "stale",
                    "detail": "t3po-dispatch last ran 200m ago",
                },
            ],
        )


if __name__ == "__main__":
    unittest.main()
