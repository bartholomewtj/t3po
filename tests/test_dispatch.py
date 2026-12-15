"""Unit tests for t3po.dispatch (admission gate, RAM, quiet hours, circuit breaker, digest-gate, health-gate)."""

from __future__ import annotations

import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path

from _helpers import create_fixture_t3_db
from t3po import bus, dispatch, platform_ops, scaffold
from t3po.core import fmt_iso

UTC = dt.timezone.utc


def GOOD_MEM() -> dict[str, float]:
    return {"commit_frac": 0.40, "free_gb": 12.0, "total_gb": 32.0}


def HIGH_MEM() -> dict[str, float]:
    return {"commit_frac": 0.90, "free_gb": 1.8, "total_gb": 32.0}


def CRIT_MEM() -> dict[str, float]:
    return {"commit_frac": 0.96, "free_gb": 0.8, "total_gb": 32.0}


class DispatchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="t3po-disp-test-")
        self.root = Path(self.tmp.name) / "ws"
        self.secrets = Path(self.tmp.name) / "secrets"
        self.t3_db = Path(self.tmp.name) / "statev2.sqlite"
        scaffold.init_workspace(
            self.root,
            owner_name="Alex",
            timezone="UTC",
            secrets_dir=self.secrets,
            t3_db_path=str(self.t3_db),
            t3_env_id="env-test",
        )
        scaffold.add_bot(
            self.root,
            slug="emails",
            name="Emails",
            blueprint="emails",
            email_address="alex@example.com",
        )
        scaffold.wire_bot(self.root, slug="router", project_id="proj-r", thread_id="th-router")
        scaffold.wire_bot(self.root, slug="emails", project_id="proj-e", thread_id="th-emails")
        platform_ops.write_secret_file(
            platform_ops.secret_wake_path("router", self.secrets), "https://relay.example/hook/router"
        )
        platform_ops.write_secret_file(
            platform_ops.secret_wake_path("emails", self.secrets), "https://relay.example/hook/emails"
        )
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
            ],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-router",
                    "status": "completed",
                    "completed_at": "2026-06-01T08:00:00Z",
                },
                {
                    "run_id": "r2",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "completed_at": "2026-06-01T08:00:00Z",
                },
            ],
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_kill_switch_and_t3_down_and_dry_run(self) -> None:
        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="ping",
            kind="task",
            wake="now",
            not_before=fmt_iso(t),
            now=t,
            root=self.root,
        )

        # Kill switch blocks everything
        ks = self.root / "router" / "state" / "dispatch.disabled"
        ks.write_text("paused\n", encoding="utf-8")
        r_dis = dispatch.dispatch_once(
            now=t, root=self.root, t3_db=self.t3_db, sdir=self.secrets, mem_fn=GOOD_MEM, t3_alive_fn=lambda: True
        )
        self.assertEqual(r_dis["status"], "disabled")
        ks.unlink()

        # T3 closed -> defers without POSTing
        posted = []
        r_down = dispatch.dispatch_once(
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: False,
            post_fn=lambda u, p: (posted.append((u, p)), ("ok", "200"))[1],
        )
        self.assertEqual(r_down["status"], "deferred_t3_down")
        self.assertEqual(posted, [])

        # Dry-run writes zero rows to wake_log / wake_reservations and leaves message pending
        r_dry = dispatch.dispatch_once(
            dry_run=True,
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: (posted.append((u, p)), ("ok", "200"))[1],
        )
        self.assertEqual(len(r_dry["sent"]), 1)
        self.assertEqual(r_dry["sent"][0]["outcome"], "dry_run")
        self.assertEqual(posted, [])
        items = bus.inbox_messages("router", root=self.root)
        self.assertEqual(items[0]["status"], "pending")

    def test_opaque_payload_and_ram_and_quiet_hours(self) -> None:
        # Quiet hours (23:00 UTC) defers normal wake, allows urgent & <24h deadline
        t_night = dt.datetime(2026, 6, 1, 23, 0, tzinfo=UTC)
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="secret-slug",
            kind="task",
            wake="now",
            subject="PRIVATE SUBJECT",
            body="PRIVATE BODY",
            not_before=fmt_iso(t_night),
            now=t_night,
            root=self.root,
        )
        r_q = dispatch.dispatch_once(
            now=t_night,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
        )
        self.assertEqual(r_q["deferred"][0]["outcome"], "deferred_quiet")

        # Urgent wake bypasses quiet hours and sends strictly opaque payload
        bus.send_message(
            from_bot="router",
            to_bot="emails",
            slug="sec-alert-slug",
            kind="alert",
            wake="now",
            priority="urgent",
            subject="SUPER SECRET",
            body="DO NOT LEAK",
            now=t_night,
            root=self.root,
        )
        seen_payloads = []
        r_urg = dispatch.dispatch_once(
            now=t_night,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=HIGH_MEM,  # above normal 85% ceiling, below urgent 93% ceiling -> urgent still admitted!
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: (seen_payloads.append(p), ("ok", "200"))[1],
        )
        self.assertEqual(len(r_urg["sent"]), 1)
        self.assertEqual(set(seen_payloads[0].keys()), {"bot", "wake", "urgency", "attemptId"})
        self.assertNotIn("SUPER SECRET", json.dumps(seen_payloads[0]))
        self.assertNotIn("sec-alert-slug", json.dumps(seen_payloads[0]))

        # Emergency RAM ceiling blocks even urgent wakes
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="crit",
            kind="alert",
            priority="urgent",
            now=t_night,
            root=self.root,
        )
        r_crit = dispatch.dispatch_once(
            now=t_night,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=CRIT_MEM,
            t3_alive_fn=lambda: True,
        )
        self.assertEqual(r_crit["deferred"][0]["outcome"], "deferred_ram")

    def test_recent_owner_chat_and_concurrency_cap_and_ambiguous_timeout(self) -> None:
        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        # Recent interactive owner chat in `emails` thread protects freshSession worker
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
            ],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-router",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:00:00Z",
                },
                {
                    "run_id": "r2",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:50:00Z",
                },
            ],
            messages=[
                {
                    "message_id": "m-u1",
                    "thread_id": "th-emails",
                    "role": "user",
                    "created_at": "2026-06-01T09:55:00Z",
                    "payload": {"createdBy": "user", "creationSource": "web", "text": "Wait, hold on"},
                }
            ],
        )
        bus.send_message(
            from_bot="router",
            to_bot="emails",
            slug="work",
            kind="task",
            wake="now",
            not_before=fmt_iso(t),
            now=t,
            root=self.root,
        )
        r_chat = dispatch.dispatch_once(
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
        )
        self.assertEqual(r_chat["deferred"][0]["detail"], "recent owner chat")

        # Ambiguous timeout holds reservation for full 10m lease
        t_later = dt.datetime(2026, 6, 1, 10, 30, tzinfo=UTC)
        r_to = dispatch.dispatch_once(
            now=t_later,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ambiguous", "TimeoutError"),
        )
        self.assertEqual(r_to["sent"][0]["outcome"], "timeout")
        # 5 minutes later, still reserved/woken -> NOT double-sent!
        r_mid = dispatch.dispatch_once(
            now=t_later + dt.timedelta(minutes=5),
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(r_mid["sent"], [])

    def test_three_strike_dead_letter_and_circuit_breaker(self) -> None:
        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        m = bus.send_message(
            from_bot="router",
            to_bot="emails",
            slug="fail3",
            kind="task",
            wake="now",
            not_before=fmt_iso(t),
            now=t,
            root=self.root,
        )
        # 3 rejected POSTs -> moves to dead + alerts router
        for step_min in (0, 5, 15):
            dispatch.dispatch_once(
                only_bot="emails",
                now=t + dt.timedelta(minutes=step_min),
                root=self.root,
                t3_db=self.t3_db,
                sdir=self.secrets,
                mem_fn=GOOD_MEM,
                t3_alive_fn=lambda: True,
                post_fn=lambda u, p: ("rejected", "http 502"),
            )
        dead = bus.list_dead_messages(root=self.root)
        self.assertEqual(len(dead), 1)
        self.assertEqual(dead[0]["id"], m["id"])
        router_inbox = bus.inbox_messages("router", root=self.root)
        self.assertTrue(any("Dead-lettered wake" in x["subject"] for x in router_inbox))

        # Circuit breaker: 4 wakes/hr for worker throttles 5th normal wake
        for i in range(4):
            tm = t + dt.timedelta(minutes=20 + i)
            msg = bus.send_message(
                from_bot="router",
                to_bot="emails",
                slug=f"cb-{i}",
                kind="task",
                wake="now",
                not_before=fmt_iso(tm),
                now=tm,
                root=self.root,
            )
            res = dispatch.dispatch_once(
                only_bot="emails",
                now=tm,
                root=self.root,
                t3_db=self.t3_db,
                sdir=self.secrets,
                mem_fn=GOOD_MEM,
                t3_alive_fn=lambda: True,
                post_fn=lambda u, p: ("ok", "200"),
            )
            self.assertEqual(len(res["sent"]), 1)
            # ack_message automatically releases the wake_reservation for that attempt!
            bus.ack_message(msg_id=msg["id"], revision=1, bot="emails", now=tm, root=self.root)

        tm5 = t + dt.timedelta(minutes=26)
        bus.send_message(
            from_bot="router",
            to_bot="emails",
            slug="cb-5",
            kind="task",
            wake="now",
            not_before=fmt_iso(tm5),
            now=tm5,
            root=self.root,
        )
        r5 = dispatch.dispatch_once(
            only_bot="emails",
            now=tm5,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(r5["deferred"][0]["outcome"], "rate_limited")

    def test_digest_gate_and_health_gate(self) -> None:
        t = dt.datetime(2026, 6, 1, 8, 30, tzinfo=UTC)
        # Empty digest -> skips at 0 tokens and does NOT write digest-seen.json or digest.html
        dg_skip = dispatch.digest_gate(
            "08:30",
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            dispatch_kwargs={"sdir": self.secrets, "mem_fn": GOOD_MEM, "t3_alive_fn": lambda: True},
        )
        self.assertEqual(dg_skip["action"], "skip")
        self.assertFalse((self.root / "router" / "state" / "digest.html").exists())
        self.assertFalse((self.root / "router" / "state" / "digest-seen.json").exists())

        # Add routine digest item -> digest_gate enqueues DG-1 and dispatches router
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="morning",
            kind="fyi",
            wake="digest",
            headline="3 newsletters archived; 1 invoice starred",
            now=t,
            root=self.root,
        )
        dg_go = dispatch.digest_gate(
            "08:30",
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            dispatch_kwargs={
                "sdir": self.secrets,
                "mem_fn": GOOD_MEM,
                "t3_alive_fn": lambda: True,
                "post_fn": lambda u, p: ("ok", "200"),
            },
        )
        self.assertEqual(dg_go["action"], "enqueued")
        self.assertEqual(dg_go["recipe"], "DG-1")
        # Strictly read-only preflight still did not write digest.html!
        self.assertFalse((self.root / "router" / "state" / "digest.html").exists())

        # Second call for same slot sees already woken -> no duplicate trigger
        dg_dup = dispatch.digest_gate(
            "08:30",
            now=t + dt.timedelta(minutes=1),
            root=self.root,
            t3_db=self.t3_db,
            dispatch_kwargs={"sdir": self.secrets, "mem_fn": GOOD_MEM, "t3_alive_fn": lambda: True},
        )
        self.assertEqual(dg_dup["action"], "already_triggered")

        # Health-gate: first run establishes rules baseline; editing POLICY.md drops wake=passive to worker
        hg1 = dispatch.health_gate(
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            t3_version_fn=lambda: "1.2.0",
            dispatch_kwargs={
                "sdir": self.secrets,
                "mem_fn": GOOD_MEM,
                "t3_alive_fn": lambda: True,
                "post_fn": lambda u, p: ("ok", "200"),
            },
        )
        # Note: W-WAKE has pending taskId so drift flags RT-1; baseline still recorded.
        self.assertIn(hg1["action"], ("green", "woken"))

        (self.root / "POLICY.md").write_text(
            (self.root / "POLICY.md").read_text(encoding="utf-8") + "\n# tweak\n", encoding="utf-8"
        )
        hg2 = dispatch.health_gate(
            now=t + dt.timedelta(days=1),
            root=self.root,
            t3_db=self.t3_db,
            t3_version_fn=lambda: "1.3.0",
            dispatch_kwargs={
                "sdir": self.secrets,
                "mem_fn": GOOD_MEM,
                "t3_alive_fn": lambda: True,
                "post_fn": lambda u, p: ("ok", "200"),
            },
        )
        self.assertEqual(hg2["passiveNotified"], ["emails"])
        self.assertTrue(any("T3 updated (1.2.0 -> 1.3.0)" in r for r in hg2["reasons"]))

    def test_workflow_aware_concurrency_interactive_exclusion_and_paused_health_gate(self) -> None:
        t = dt.datetime(2026, 6, 1, 10, 0, tzinfo=UTC)
        # 1. Interactive non-bot thread running + waiting/paused workflows MUST NOT starve bot wakes (cap=2)
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
                {"thread_id": "th-owner-coding", "project_id": "proj-dev", "title": "Interactive Coding"},
            ],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-router",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:00:00Z",
                },
                {
                    "run_id": "r2",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:00:00Z",
                },
                {"run_id": "r3", "thread_id": "th-owner-coding", "status": "running", "completed_at": None},
            ],
            workflow_runs=[
                {"run_id": "wf-wait", "workflow": "cleanup", "status": "waiting", "detail": "Waiting for approval"},
                {
                    "run_id": "wf-paused",
                    "workflow": "nightly-sync",
                    "status": "paused",
                    "detail": "Step failed: timeout",
                },
            ],
        )
        bus.send_message(
            from_bot="router",
            to_bot="emails",
            slug="bg1",
            kind="task",
            wake="now",
            not_before=fmt_iso(t),
            now=t,
            root=self.root,
        )
        sent_bots: list[str] = []
        r_ok = dispatch.dispatch_once(
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: (sent_bots.append(p["bot"]), ("ok", "200"))[1],
        )
        self.assertEqual(sent_bots, ["emails"])
        self.assertEqual(r_ok["deferred"], [])

        # 2. Active bot thread + 1 running workflow driving that SAME bot thread deduplicate to 1 slot (< cap=2);
        # adding a 2nd independent running workflow hits cap=2 -> routine worker wake deferred, needs_owner bypasses!
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
            ],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-router",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:00:00Z",
                },
                {"run_id": "r2", "thread_id": "th-emails", "status": "running", "completed_at": None},
            ],
            workflow_runs=[
                {"run_id": "wf-shared", "workflow": "mail-step", "status": "running"},
                {"run_id": "wf-other", "workflow": "site-probe", "status": "running"},
            ],
            workflow_steps=[
                {"run_id": "wf-shared", "name": "triage", "status": "running", "thread_id": "th-emails"},
            ],
        )
        # Clear previous reservation and queue a routine wake to router (slots: th-emails [deduped with wf-shared] + wf-other = 2 >= cap=2)
        bus.ack_message(
            msg_id=bus.inbox_messages("emails", root=self.root)[0]["id"],
            revision=1,
            bot="emails",
            now=t,
            root=self.root,
        )
        bus.send_message(
            from_bot="emails",
            to_bot="router",
            slug="routine-cap",
            kind="task",
            wake="now",
            not_before=fmt_iso(t),
            now=t,
            root=self.root,
        )
        r_cap = dispatch.dispatch_once(
            now=t,
            root=self.root,
            t3_db=self.t3_db,
            sdir=self.secrets,
            mem_fn=GOOD_MEM,
            t3_alive_fn=lambda: True,
            post_fn=lambda u, p: ("ok", "200"),
        )
        self.assertEqual(r_cap["sent"], [])
        self.assertTrue(
            any(d["outcome"] == "deferred_busy" and "busy=2 >= cap=2" in d["detail"] for d in r_cap["deferred"])
        )

        # 3. Health-gate alerts on paused durable workflows
        create_fixture_t3_db(
            self.t3_db,
            threads=[
                {"thread_id": "th-router", "project_id": "proj-r", "title": "t3po"},
                {"thread_id": "th-emails", "project_id": "proj-e", "title": "Emails"},
            ],
            runs=[
                {
                    "run_id": "r1",
                    "thread_id": "th-router",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:00:00Z",
                },
                {
                    "run_id": "r2",
                    "thread_id": "th-emails",
                    "status": "completed",
                    "completed_at": "2026-06-01T09:00:00Z",
                },
            ],
            workflow_runs=[
                {
                    "run_id": "wf-paused",
                    "workflow": "nightly-sync",
                    "status": "paused",
                    "detail": "Step failed: timeout",
                },
            ],
        )
        hg = dispatch.health_gate(dry_run=True, now=t, root=self.root, t3_db=self.t3_db, t3_version_fn=lambda: "1.2.0")
        self.assertTrue(any("1 paused durable workflow(s)" in r for r in hg["reasons"]))


if __name__ == "__main__":
    unittest.main()
