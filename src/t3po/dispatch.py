"""Admission-gated wake dispatcher, zero-token digest-gate, and daily health-gate for t3po."""

from __future__ import annotations

import datetime as dt
import hashlib
import http.client
import json
import socket
import sqlite3
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from . import __version__, botd, bus, platform_ops, t3db
from .config import (
    load_config,
    now_local,
    router_state_dir,
    secrets_dir_for,
    to_local_dt,
)
from .config import router_slug as cfg_router_slug
from .core import fmt_utc, normalize_hhmm, parse_iso, parse_registry, read_text

RETRY_BACKOFF_MIN = (10, 20, 40)
FAIL_BACKOFF_MIN = (2, 5, 10)
PROBE_STALE_FACTOR = 1.5
USER_AGENT = f"t3po/{__version__}"

_AMBIGUOUS_EXC = (
    TimeoutError,
    socket.timeout,
    http.client.RemoteDisconnected,
    http.client.IncompleteRead,
    http.client.BadStatusLine,
    http.client.HTTPException,
    ConnectionResetError,
    BrokenPipeError,
)


def _parse_hhmm(val: str | int, default_h: int) -> tuple[int, int]:
    if isinstance(val, int):
        return max(0, min(23, val)), 0
    s = str(val or "").strip()
    if ":" in s:
        p = s.split(":", 1)
        try:
            return max(0, min(23, int(p[0]))), max(0, min(59, int(p[1])))
        except ValueError:
            pass
    try:
        return max(0, min(23, int(s))), 0
    except ValueError:
        return default_h, 0


def is_quiet_hours(t: dt.datetime, cfg: dict[str, Any]) -> bool:
    adm = cfg.get("admission") or {}
    if not adm.get("quiet_hours_enabled", True):
        return False
    local_t = to_local_dt(t, cfg)
    fh, fm = _parse_hhmm(adm.get("quiet_from", "22:00"), 22)
    uh, um = _parse_hhmm(adm.get("quiet_until", "07:00"), 7)
    cur = local_t.hour * 60 + local_t.minute
    start = fh * 60 + fm
    end = uh * 60 + um
    if start == end:
        return False
    if start > end:
        return cur >= start or cur < end
    return start <= cur < end


def next_quiet_end(t: dt.datetime, cfg: dict[str, Any]) -> dt.datetime:
    adm = cfg.get("admission") or {}
    local_t = to_local_dt(t, cfg)
    uh, um = _parse_hhmm(adm.get("quiet_until", "07:00"), 7)
    # Build wall-clock candidate cleanly in local timezone (preserving DST rules on next day).
    target_date = local_t.date()
    if (local_t.hour, local_t.minute) >= (uh, um):
        target_date = target_date + dt.timedelta(days=1)
    naive = dt.datetime(target_date.year, target_date.month, target_date.day, uh, um, 0)
    tz_name = str(cfg.get("timezone") or "local").strip()
    if not tz_name or tz_name.lower() == "local":
        return naive.astimezone()
    return naive.replace(tzinfo=local_t.tzinfo)


def concurrency_cap_for(t: dt.datetime, cfg: dict[str, Any]) -> int:
    adm = cfg.get("admission") or {}
    base = int(adm.get("concurrency_cap", 2))
    windows = adm.get("concurrency_windows") or []
    if not windows:
        return base
    local_t = to_local_dt(t, cfg)
    # Python weekday: Mon=0..Sun=6; allow ISO/JS weekday (Sun=0..Sat=6) via "sun".."sat" or 0..6 (Sun=0)
    js_wday = (local_t.weekday() + 1) % 7
    cur = local_t.hour * 60 + local_t.minute
    for w in windows:
        if not isinstance(w, dict):
            continue
        wd = w.get("weekday")
        if wd is not None and int(wd) != js_wday:
            continue
        fh, fm = _parse_hhmm(w.get("from", "00:00"), 0)
        uh, um = _parse_hhmm(w.get("until", "23:59"), 23)
        if fh * 60 + fm <= cur <= uh * 60 + um:
            return int(w.get("cap", base))
    return base


def default_post(url: str, payload: dict[str, Any], timeout: int = 20) -> tuple[str, str]:
    """POST opaque JSON payload to T3 webhook relay. Never exposes URL or secret in detail."""
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    req = urllib.request.Request(
        url,
        body,
        {"Content-Type": "application/json", "User-Agent": USER_AGENT},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            status = getattr(r, "status", 200)
            if 200 <= status < 300:
                return "ok", str(status)
            return "rejected", f"http {status}"
    except urllib.error.HTTPError as e:
        code = e.code
        try:
            e.close()
        except Exception:  # noqa: BLE001
            pass
        return "rejected", f"http {code}"
    except _AMBIGUOUS_EXC as e:
        return "ambiguous", type(e).__name__
    except urllib.error.URLError as e:
        if isinstance(e.reason, _AMBIGUOUS_EXC):
            return "ambiguous", type(e.reason).__name__
        return "rejected", f"urlerror {type(e.reason).__name__}"
    except OSError as e:
        return "rejected", f"oserror {type(e).__name__}"


def _log_wake(
    conn: sqlite3.Connection,
    bot: str,
    ts: str,
    urgency: str,
    attempt_id: str | None,
    outcome: str,
    detail: str = "",
) -> None:
    conn.execute(
        "INSERT INTO wake_log (bot, triggered_at, urgency, attempt_id, outcome, detail) VALUES (?,?,?,?,?,?)",
        (bot, ts, urgency, attempt_id, outcome, detail[:240]),
    )


def _record_dead_alert(
    conn: sqlite3.Connection,
    row: dict[str, Any],
    reason: str,
    now: dt.datetime,
    root: Path,
    cfg: dict[str, Any],
) -> None:
    rslug = cfg_router_slug(cfg)
    target = str(row["to_bot"]).lower()
    if target == rslug:
        # Router itself dead-lettered: record probe error so dashboard/health flags it without recursion.
        conn.execute(
            """INSERT INTO probe_state (
                   probe_id, bot, expected_cadence_min, last_run_at, last_status,
                   last_summary, baseline_json, consecutive_failures
               ) VALUES ('dispatch-dead', ?, 0, ?, 'error', ?, '{}', 1)
               ON CONFLICT(probe_id) DO UPDATE SET
                   last_run_at = excluded.last_run_at,
                   last_status = 'error',
                   last_summary = excluded.last_summary,
                   consecutive_failures = consecutive_failures + 1""",
            (rslug, fmt_utc(now), f"Router wake dead-lettered: {row['id']} ({reason})"),
        )
        return
    bus.send_message(
        from_bot="probe:dispatch",
        to_bot=rslug,
        slug=f"dead-{target}",
        kind="alert",
        wake="now",
        priority="normal",
        subject=f"Dead-lettered wake for {target}",
        headline=f"{target} failed 3 wake attempts ({reason})",
        body=f"Bus row `{row['id']}` for `{target}` moved to `dead` ({reason}). Inspect with `bus dead` and clear with `bus dismiss-dead`.",
        dedupe_key=f"dead:{target}:{row['id']}",
        now=now,
        root=root,
        trusted_internal=True,
        refresh_snapshot=False,
        conn=conn,
    )


def _recover_leases(
    conn: sqlite3.Connection,
    active_bot_folders: set[str],
    now: dt.datetime,
    root: Path,
    cfg: dict[str, Any],
) -> dict[str, int]:
    now_iso = fmt_utc(now)
    max_att = int((cfg.get("admission") or {}).get("max_wake_attempts", 3))
    exp_res = conn.execute("DELETE FROM wake_reservations WHERE expires_at <= ?", (now_iso,)).rowcount
    expired_rows = conn.execute(
        """SELECT id, to_bot, wake_attempts FROM messages
           WHERE status = 'woken' AND claim_expires_at IS NOT NULL AND claim_expires_at <= ?""",
        (now_iso,),
    ).fetchall()
    requeued = 0
    dead = 0
    for row in expired_rows:
        if str(row["to_bot"]).lower() in active_bot_folders:
            continue
        att = int(row["wake_attempts"] or 1)
        if att >= max_att:
            conn.execute(
                """UPDATE messages
                   SET status = 'dead', claim_token = NULL, claim_expires_at = NULL,
                       ack_reason = 'lease expired after max wake attempts'
                   WHERE id = ?""",
                (row["id"],),
            )
            _record_dead_alert(conn, dict(row), "lease expired after max attempts", now, root, cfg)
            dead += 1
        else:
            idx = min(max(att - 1, 0), len(RETRY_BACKOFF_MIN) - 1)
            nb = fmt_utc(now + dt.timedelta(minutes=RETRY_BACKOFF_MIN[idx]))
            conn.execute(
                """UPDATE messages
                   SET status = 'pending', claim_token = NULL, claim_expires_at = NULL, not_before = ?
                   WHERE id = ?""",
                (nb, row["id"]),
            )
            requeued += 1
    return {"expired_reservations": int(exp_res or 0), "requeued": requeued, "dead": dead}


def _has_urgent_deadline(rows: list[dict[str, Any]], now: dt.datetime) -> bool:
    now_utc = now.astimezone(dt.timezone.utc)
    for row in rows:
        if not row.get("needs_owner") or not row.get("deadline_at"):
            continue
        dl = parse_iso(row["deadline_at"])
        if dl is not None and (dl.astimezone(dt.timezone.utc) - now_utc).total_seconds() <= 86400:
            return True
    return False


@dataclass(frozen=True)
class _AdmissionLimits:
    """Admission thresholds read from `config.admission` once per dispatch pass."""

    ram_gate_enabled: bool
    norm_commit_max: float
    norm_free_min: float
    urg_commit_max: float
    urg_free_min: float
    router_hr_limit: int
    worker_hr_limit: int
    res_ttl_min: int
    lease_min: int
    max_att: int
    aging_min: int

    @classmethod
    def from_admission(cls, adm: dict[str, Any]) -> _AdmissionLimits:
        """Parse thresholds with their defaults, in a fixed order."""
        return cls(
            ram_gate_enabled=bool(adm.get("ram_gate_enabled", True)),
            norm_commit_max=float(adm.get("normal_commit_max", 0.85)),
            norm_free_min=float(adm.get("normal_free_gb_min", 3.0)),
            urg_commit_max=float(adm.get("urgent_commit_max", 0.93)),
            urg_free_min=float(adm.get("urgent_free_gb_min", 1.2)),
            router_hr_limit=int(adm.get("router_max_wakes_per_hr", 8)),
            worker_hr_limit=int(adm.get("worker_max_wakes_per_hr", 4)),
            res_ttl_min=int(adm.get("reservation_ttl_min", 3)),
            lease_min=int(adm.get("claim_lease_min", 10)),
            max_att=int(adm.get("max_wake_attempts", 3)),
            aging_min=int(adm.get("aging_promote_min", 120)),
        )


@dataclass
class _DispatchPass:
    """State shared by the phases of one dispatch pass (inputs, open bus connection, and results)."""

    r: Path
    cfg: dict[str, Any]
    rslug: str
    t: dt.datetime
    now_iso: str
    reg: list[dict[str, str]]
    folder_to_tid: dict[str, str]
    t3_db: Path | None
    recent_min: int
    mem_reader: Callable[[], Any]
    cap: int
    quiet: bool
    post: Callable[[str, dict[str, Any]], tuple[str, str]]
    sec_dir: Path
    dry_run: bool
    limits: _AdmissionLimits
    c: sqlite3.Connection
    sent: list[dict[str, Any]] = field(default_factory=list)
    deferred: list[dict[str, Any]] = field(default_factory=list)
    recovered: dict[str, int] = field(default_factory=dict)
    dry_reserved: set[str] = field(default_factory=set)

    @property
    def one_hour_ago(self) -> str:
        """Start of the circuit-breaker window."""
        return fmt_utc(self.t - dt.timedelta(hours=1))

    @property
    def aging_cutoff(self) -> dt.datetime:
        """Rows created (and last attempted) before this may bypass the circuit breaker."""
        return self.t - dt.timedelta(minutes=self.limits.aging_min)


@dataclass(frozen=True)
class _LiveSlots:
    """Busy-slot facts from a fresh T3 activity read taken inside a bot's reservation transaction."""

    active_threads: Any
    active_wf_slots: Any
    pending_wh_slots: Any
    recent_owner_bots: Any

    @classmethod
    def from_activity(cls, t3_live: dict[str, Any]) -> _LiveSlots:
        """Pick the slot sets out of a `query_t3_activity` result."""
        return cls(
            active_threads=t3_live["activeThreads"],
            active_wf_slots=t3_live.get("activeWorkflowSlots") or set(),
            pending_wh_slots=t3_live["pendingWebhookSlots"],
            recent_owner_bots=t3_live["recentOwnerBots"],
        )


@dataclass(frozen=True)
class _BotWake:
    """One bot's due rows and the admission flags derived from them."""

    bot: str
    rows: list[dict[str, Any]]
    msg_ids: list[str]
    tid: str | None
    has_urgent: bool
    has_deadline_bypass: bool
    has_needs_owner: bool
    has_gate: bool
    has_system_alert: bool
    urgency: str
    log_urgency: str


@dataclass(frozen=True)
class _Claim:
    """A committed reservation that is ready to be posted to the bot's webhook."""

    url: str
    attempt_id: str
    claim_ids: list[str]
    urgency: str
    log_urgency: str


def _bot_wake(p: _DispatchPass, bot: str, rows: list[dict[str, Any]]) -> _BotWake:
    """Derive urgency, owner, gate, and system-alert flags for a bot's due rows."""
    has_urgent = any(x["priority"] == "urgent" for x in rows)
    has_deadline_bypass = _has_urgent_deadline(rows, p.t)
    has_needs_owner = any(x["needs_owner"] for x in rows)
    has_gate = any(str(x["kind"]) == "gate" for x in rows)
    has_system_alert = any(str(x["from_bot"]) == "probe:dispatch" for x in rows)
    urgency = "urgent" if has_urgent else "normal"
    log_urgency = "system" if (has_system_alert and not has_urgent) else urgency
    msg_ids = [x["id"] for x in rows]
    tid = p.folder_to_tid.get(bot)
    return _BotWake(
        bot=bot,
        rows=rows,
        msg_ids=msg_ids,
        tid=tid,
        has_urgent=has_urgent,
        has_deadline_bypass=has_deadline_bypass,
        has_needs_owner=has_needs_owner,
        has_gate=has_gate,
        has_system_alert=has_system_alert,
        urgency=urgency,
        log_urgency=log_urgency,
    )


def _defer(
    p: _DispatchPass,
    bot: str,
    log_urgency: str,
    outcome: str,
    detail: str,
    *,
    log_detail: str | None = None,
) -> None:
    """Log a deferral and commit the bot's transaction (skipped in dry-run), then report it."""
    if not p.dry_run:
        _log_wake(p.c, bot, p.now_iso, log_urgency, None, outcome, detail if log_detail is None else log_detail)
        p.c.execute("COMMIT")
    p.deferred.append({"bot": bot, "outcome": outcome, "detail": detail})


def _defer_all_t3_down(p: _DispatchPass, alive: bool, target_filter: str | None) -> dict[str, Any]:
    """Defer every due bot when T3 is down or unreadable; nothing is claimed or recovered."""
    c = p.c
    due_bots = sorted(
        {
            row["to_bot"].lower()
            for row in c.execute(
                "SELECT to_bot FROM messages WHERE status = 'pending' AND wake_class = 'now' AND not_before <= ?",
                (p.now_iso,),
            ).fetchall()
            if not target_filter or row["to_bot"].lower() == target_filter
        }
    )
    if not due_bots:
        return {"status": "idle", "sent": [], "deferred": [], "recovered": {}}
    reason = "t3 not running" if not alive else "t3 sqlite unreadable"
    if not p.dry_run:
        c.execute("BEGIN IMMEDIATE")
        for b in due_bots:
            _log_wake(c, b, p.now_iso, "normal", None, "deferred_t3_down", reason)
        c.execute("COMMIT")
    for b in due_bots:
        p.deferred.append({"bot": b, "outcome": "deferred_t3_down", "detail": reason})
    return {"status": "deferred_t3_down", "sent": [], "deferred": p.deferred, "recovered": {}}


def _select_due_rows(c: sqlite3.Connection, now_iso: str, target_filter: str | None) -> list[dict[str, Any]]:
    """Return pending `now` rows whose not_before has passed, optionally for one bot."""
    return [
        dict(row)
        for row in c.execute(
            """SELECT id, created_at, from_bot, to_bot, kind, priority, needs_owner, deadline_at, not_before, last_attempt_at
               FROM messages
               WHERE status = 'pending' AND wake_class = 'now' AND not_before <= ?
               ORDER BY created_at ASC""",
            (now_iso,),
        ).fetchall()
        if not target_filter or row["to_bot"].lower() == target_filter
    ]


def _order_bots(due_rows: list[dict[str, Any]], t: dt.datetime) -> list[str]:
    """Order target bots: any urgent row first, then any needs-owner row, then oldest row."""
    by_bot: dict[str, list[dict[str, Any]]] = {}
    for row in due_rows:
        by_bot.setdefault(row["to_bot"].lower(), []).append(row)

    def bot_sort_key(item: tuple[str, list[dict[str, Any]]]):
        _, rows = item
        has_urg = any(x["priority"] == "urgent" for x in rows) or _has_urgent_deadline(rows, t)
        has_own = any(x["needs_owner"] for x in rows)
        oldest = min(x["created_at"] for x in rows)
        return (0 if has_urg else 1, 0 if has_own else 1, oldest)

    return [b for b, _ in sorted(by_bot.items(), key=bot_sort_key)]


def _pending_rows_for_bot(c: sqlite3.Connection, bot: str, now_iso: str) -> list[dict[str, Any]]:
    """Re-read one bot's due rows inside its reservation transaction."""
    return [
        dict(row)
        for row in c.execute(
            """SELECT id, created_at, from_bot, to_bot, kind, priority, needs_owner,
                      deadline_at, not_before, last_attempt_at
               FROM messages
               WHERE to_bot = ? AND status = 'pending' AND wake_class = 'now' AND not_before <= ?
               ORDER BY created_at ASC""",
            (bot, now_iso),
        ).fetchall()
    ]


def _quiet_hours_gate(p: _DispatchPass, w: _BotWake) -> bool:
    """Hold non-urgent rows until quiet hours end; True when the bot was deferred."""
    if not (p.quiet and not (w.has_urgent or w.has_deadline_bypass)):
        return False
    morning_iso = fmt_utc(next_quiet_end(p.t, p.cfg))
    if not p.dry_run:
        ph = ",".join("?" * len(w.msg_ids))
        p.c.execute(f"UPDATE messages SET not_before = ? WHERE id IN ({ph})", (morning_iso, *w.msg_ids))
    _defer(p, w.bot, w.log_urgency, "deferred_quiet", morning_iso, log_detail=f"held until {morning_iso}")
    return True


def _ram_and_cap_gate(p: _DispatchPass, w: _BotWake, mem: Any, total_busy: int) -> bool:
    """Apply the RAM ceilings and the concurrency cap; True when the bot was deferred."""
    lim = p.limits
    if w.has_urgent:
        if mem is not None and (mem["commit_frac"] >= lim.urg_commit_max or mem["free_gb"] < lim.urg_free_min):
            detail = f"emergency RAM ceiling commit={mem['commit_frac']:.3f} free={mem['free_gb']:.2f}GB"
            _defer(p, w.bot, w.log_urgency, "deferred_ram", detail)
            return True
        return False
    if mem is None:
        _defer(
            p,
            w.bot,
            w.log_urgency,
            "deferred_ram",
            "memory unreadable",
            log_detail="memory unreadable (fail conservative)",
        )
        return True
    if mem["commit_frac"] >= lim.norm_commit_max or mem["free_gb"] < lim.norm_free_min:
        detail = f"commit={mem['commit_frac']:.3f} free={mem['free_gb']:.2f}GB"
        _defer(p, w.bot, w.log_urgency, "deferred_ram", detail)
        return True
    if total_busy >= p.cap and not (w.has_needs_owner or w.has_gate):
        detail = f"busy={total_busy} >= cap={p.cap}"
        _defer(p, w.bot, w.log_urgency, "deferred_busy", detail)
        return True
    return False


def _notify_circuit_breaker(p: _DispatchPass, bot: str, recent_wakes: int, limit: int, msg_ids: list[str]) -> None:
    """Alert the router once per bot per hour that the wake circuit breaker tripped."""
    rslug = p.rslug
    cb_key = f"circuit-breaker:{bot}:{p.t:%Y%m%d%H}"
    already = p.c.execute(
        "SELECT 1 FROM messages WHERE to_bot = ? AND dedupe_key = ?",
        (rslug, cb_key),
    ).fetchone()
    if already is None:
        bus.send_message(
            from_bot="probe:dispatch",
            to_bot=rslug,
            slug=f"rate-limit-{bot}",
            kind="alert",
            wake="now",
            priority="normal",
            subject=f"Wake circuit breaker tripped for {bot}",
            headline=f"{bot} hit {recent_wakes}/{limit} wakes in 1h; non-urgent wakes throttled",
            body=f"Bot `{bot}` reached {recent_wakes} wakes in the last hour (limit {limit}). Pending ids: {', '.join(msg_ids)}",
            dedupe_key=cb_key,
            now=p.t,
            root=p.r,
            trusted_internal=True,
            refresh_snapshot=False,
            conn=p.c,
        )


def _circuit_breaker_gate(p: _DispatchPass, w: _BotWake) -> bool:
    """Rate-limit normal wakes per bot per hour; True when the bot was deferred."""
    # Circuit breaker: exempt urgent and system alerts; aging promotes at most once per 2h.
    if w.has_urgent or w.has_system_alert:
        return False
    bot = w.bot
    c = p.c
    limit = p.limits.router_hr_limit if bot == p.rslug else p.limits.worker_hr_limit
    recent_wakes = c.execute(
        """SELECT COUNT(*) FROM wake_log
           WHERE bot = ? AND triggered_at >= ?
             AND outcome IN ('sent_200', 'timeout') AND urgency = 'normal'""",
        (bot, p.one_hour_ago),
    ).fetchone()[0]
    aging_cutoff = p.aging_cutoff
    aged_eligible = False
    for x in w.rows:
        cdt = parse_iso(x["created_at"])
        ldt = parse_iso(x.get("last_attempt_at"))
        if cdt is not None and cdt <= aging_cutoff and (ldt is None or ldt <= aging_cutoff):
            aged_eligible = True
            break
    if recent_wakes >= limit and not aged_eligible:
        detail = f"wakes_1h={recent_wakes} >= limit={limit}"
        if not p.dry_run:
            _log_wake(c, bot, p.now_iso, w.log_urgency, None, "rate_limited", detail)
            if bot != p.rslug:
                _notify_circuit_breaker(p, bot, recent_wakes, limit, w.msg_ids)
            c.execute("COMMIT")
        p.deferred.append({"bot": bot, "outcome": "rate_limited", "detail": detail})
        return True
    return False


def _admission_gate(p: _DispatchPass, w: _BotWake, live: _LiveSlots, mem: Any) -> bool:
    """Run the quiet-hours, busy, RAM/concurrency, and rate-limit gates in order; True when deferred."""
    bot = w.bot
    if _quiet_hours_gate(p, w):
        return True

    reserved_bots = {
        row["bot"].lower()
        for row in p.c.execute("SELECT bot FROM wake_reservations WHERE expires_at > ?", (p.now_iso,)).fetchall()
    } | p.dry_reserved

    if (w.tid and (w.tid in live.active_threads or w.tid in live.pending_wh_slots)) or bot in reserved_bots:
        _defer(p, bot, w.log_urgency, "deferred_busy", "target active or reserved")
        return True

    if bot != p.rslug and not w.has_urgent and bot in live.recent_owner_bots:
        _defer(p, bot, w.log_urgency, "deferred_busy", "recent owner chat")
        return True

    # Count background automation slots: active registered bot threads + running durable workflows
    # (deduplicated against bot threads they drive; excluding waiting/paused workflows & interactive chats)
    # + pending webhooks + unexpired reservations.
    busy_slots = set(live.active_threads) | set(live.active_wf_slots) | set(live.pending_wh_slots)
    for rb in reserved_bots:
        busy_slots.add(p.folder_to_tid.get(rb) or f"bot:{rb}")
    total_busy = len(busy_slots)

    if _ram_and_cap_gate(p, w, mem, total_busy):
        return True
    return _circuit_breaker_gate(p, w)


def _claim_rows(p: _DispatchPass, w: _BotWake) -> _Claim | None:
    """Reserve the bot and lease its rows, then commit; None when there is no URL or in dry-run."""
    bot = w.bot
    c = p.c
    url = platform_ops.load_webhook_url(bot, p.sec_dir)
    if not url:
        _defer(p, bot, w.log_urgency, "no_url", f"missing wake-{bot}-url")
        return None

    claim_ids = w.msg_ids
    attempt_id = str(uuid.uuid4())
    if p.dry_run:
        p.dry_reserved.add(bot)
        p.sent.append({"bot": bot, "urgency": w.urgency, "count": len(claim_ids), "outcome": "dry_run"})
        return None

    res_exp = fmt_utc(p.t + dt.timedelta(minutes=p.limits.res_ttl_min))
    lease_exp = fmt_utc(p.t + dt.timedelta(minutes=p.limits.lease_min))
    c.execute("DELETE FROM wake_reservations WHERE bot = ? AND expires_at <= ?", (bot, p.now_iso))
    c.execute(
        """INSERT INTO wake_reservations (bot, attempt_id, urgency, reserved_at, expires_at, http_status)
           VALUES (?,?,?,?,?,'in_flight')""",
        (bot, attempt_id, w.urgency, p.now_iso, res_exp),
    )
    ph = ",".join("?" * len(claim_ids))
    c.execute(
        f"""UPDATE messages
            SET status = 'woken', claim_token = ?, claim_expires_at = ?,
                wake_attempts = wake_attempts + 1, last_attempt_at = ?
            WHERE id IN ({ph}) AND status = 'pending'""",
        (attempt_id, lease_exp, p.now_iso, *claim_ids),
    )
    c.execute("COMMIT")
    return _Claim(url=url, attempt_id=attempt_id, claim_ids=claim_ids, urgency=w.urgency, log_urgency=w.log_urgency)


def _admit_and_claim(p: _DispatchPass, bot: str) -> _Claim | None:
    """Re-check one bot's rows and T3 state, run the admission gates, and claim the rows if admitted."""
    rows = _pending_rows_for_bot(p.c, bot, p.now_iso)
    if not rows:
        if not p.dry_run:
            p.c.execute("COMMIT")
        return None

    t3_live = t3db.query_t3_activity(p.t3_db, p.reg, p.t, router_slug=p.rslug, recent_owner_min=p.recent_min, cfg=p.cfg)
    if not t3_live["ok"]:
        _defer(p, bot, "normal", "deferred_t3_down", "t3 sqlite unreadable")
        return None

    live = _LiveSlots.from_activity(t3_live)
    mem = p.mem_reader() if p.limits.ram_gate_enabled else {"commit_frac": 0.0, "free_gb": 999.0, "total_gb": 999.0}
    w = _bot_wake(p, bot, rows)
    if _admission_gate(p, w, live, mem):
        return None
    return _claim_rows(p, w)


def _reserve_bot(p: _DispatchPass, bot: str) -> _Claim | None:
    """Run one bot's short reservation transaction, rolling back on any error."""
    if not p.dry_run:
        p.c.execute("BEGIN IMMEDIATE")
    try:
        return _admit_and_claim(p, bot)
    except BaseException:
        if not p.dry_run:
            try:
                p.c.execute("ROLLBACK")
            except sqlite3.Error:
                pass
        raise


def _release_rejected_claim(p: _DispatchPass, bot: str, claim: _Claim, detail: str) -> None:
    """After a rejected POST, drop the reservation and requeue or dead-letter each claimed row."""
    c = p.c
    c.execute("DELETE FROM wake_reservations WHERE bot = ? AND attempt_id = ?", (bot, claim.attempt_id))
    ph = ",".join("?" * len(claim.claim_ids))
    claimed = c.execute(
        f"SELECT id, to_bot, wake_attempts FROM messages WHERE id IN ({ph}) AND claim_token = ?",
        (*claim.claim_ids, claim.attempt_id),
    ).fetchall()
    for row in claimed:
        att = int(row["wake_attempts"] or 1)
        if att >= p.limits.max_att:
            c.execute(
                """UPDATE messages
                   SET status = 'dead', claim_token = NULL, claim_expires_at = NULL,
                       ack_reason = ?
                   WHERE id = ?""",
                (f"webhook rejected ({detail})", row["id"]),
            )
            _record_dead_alert(c, dict(row), f"webhook rejected: {detail}", p.t, p.r, p.cfg)
        else:
            idx = min(max(att - 1, 0), len(FAIL_BACKOFF_MIN) - 1)
            nb = fmt_utc(p.t + dt.timedelta(minutes=FAIL_BACKOFF_MIN[idx]))
            c.execute(
                """UPDATE messages
                   SET status = 'pending', claim_token = NULL, claim_expires_at = NULL, not_before = ?
                   WHERE id = ?""",
                (nb, row["id"]),
            )


def _record_post_outcome(p: _DispatchPass, bot: str, claim: _Claim, kind: str, detail: str) -> None:
    """Record an ok, ambiguous (timeout), or rejected webhook POST for a claimed bot."""
    c = p.c
    attempt_id = claim.attempt_id
    count = len(claim.claim_ids)
    if kind == "ok":
        c.execute(
            "UPDATE wake_reservations SET http_status = ? WHERE bot = ? AND attempt_id = ?",
            (detail, bot, attempt_id),
        )
        _log_wake(c, bot, p.now_iso, claim.log_urgency, attempt_id, "sent_200", f"count={count}")
        p.sent.append({"bot": bot, "urgency": claim.urgency, "count": count, "outcome": "sent_200"})
    elif kind == "ambiguous":
        ambig_exp = fmt_utc(p.t + dt.timedelta(minutes=p.limits.lease_min))
        c.execute(
            "UPDATE wake_reservations SET http_status = 'timeout', expires_at = ? WHERE bot = ? AND attempt_id = ?",
            (ambig_exp, bot, attempt_id),
        )
        _log_wake(c, bot, p.now_iso, claim.log_urgency, attempt_id, "timeout", detail)
        p.sent.append({"bot": bot, "urgency": claim.urgency, "count": count, "outcome": "timeout"})
    else:
        _release_rejected_claim(p, bot, claim, detail)
        _log_wake(c, bot, p.now_iso, claim.log_urgency, attempt_id, "failed", detail)
        p.deferred.append({"bot": bot, "outcome": "failed", "detail": detail})


def _post_and_record(p: _DispatchPass, bot: str, claim: _Claim) -> None:
    """POST the opaque wake envelope outside any transaction, then record the outcome in its own transaction."""
    # Opaque slug-free webhook envelope: zero user/model text crosses the relay.
    payload = {
        "bot": bot,
        "wake": "now",
        "urgency": claim.urgency,
        "attemptId": claim.attempt_id,
    }
    kind, detail = p.post(claim.url, payload)
    try:
        p.c.execute("BEGIN IMMEDIATE")
        _record_post_outcome(p, bot, claim, kind, detail)
        p.c.execute("COMMIT")
    except BaseException:
        try:
            p.c.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise


def dispatch_once(
    *,
    dry_run: bool = False,
    only_bot: str | None = None,
    now: dt.datetime | None = None,
    root: Path | str,
    t3_db: Path | None = None,
    sdir: Path | None = None,
    mem_fn=None,
    t3_alive_fn=None,
    post_fn=None,
) -> dict[str, Any]:
    """Run one admission-gated dispatch pass over `shared/bus.sqlite`."""
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    adm = cfg.get("admission") or {}
    t = now if now is not None else now_local(cfg)
    now_iso = fmt_utc(t)

    kill_switch = router_state_dir(r, cfg) / "dispatch.disabled"
    if kill_switch.exists():
        return {"status": "disabled", "sent": [], "deferred": [], "recovered": {}}

    db = bus.db_path(r)
    if not db.is_file():
        return {"status": "no_bus", "sent": [], "deferred": [], "recovered": {}}

    reg = parse_registry(r / "registry.md")
    folder_to_tid = {row["folder"].lower(): row["threadId"] for row in reg if row.get("folder")}
    tid_to_folder = {row["threadId"]: row["folder"].lower() for row in reg if row.get("threadId")}

    alive = (t3_alive_fn or platform_ops.is_t3_running)()
    recent_min = int(adm.get("recent_owner_chat_min", 15))
    t3_act = t3db.query_t3_activity(t3_db, reg, t, router_slug=rslug, recent_owner_min=recent_min, cfg=cfg)
    mem_reader = mem_fn or platform_ops.system_memory
    cap = concurrency_cap_for(t, cfg)
    quiet = is_quiet_hours(t, cfg)
    post = post_fn or default_post
    target_filter = only_bot.lower() if only_bot else None
    sec_dir = Path(sdir) if sdir is not None else secrets_dir_for(cfg)
    limits = _AdmissionLimits.from_admission(adm)

    c = bus.connect(db, readonly=dry_run)
    assert c is not None
    p = _DispatchPass(
        r=r,
        cfg=cfg,
        rslug=rslug,
        t=t,
        now_iso=now_iso,
        reg=reg,
        folder_to_tid=folder_to_tid,
        t3_db=t3_db,
        recent_min=recent_min,
        mem_reader=mem_reader,
        cap=cap,
        quiet=quiet,
        post=post,
        sec_dir=sec_dir,
        dry_run=dry_run,
        limits=limits,
        c=c,
    )

    try:
        # 1. Check T3 liveness & readability BEFORE any lease recovery.
        if not alive or not t3_act["ok"]:
            return _defer_all_t3_down(p, alive, target_filter)

        # 2. Lease recovery (skipped in --dry-run).
        if not dry_run:
            active_folders = {tid_to_folder[tid] for tid in t3_act["activeThreads"] if tid in tid_to_folder}
            c.execute("BEGIN IMMEDIATE")
            p.recovered = _recover_leases(c, active_folders, t, r, cfg)
            c.execute("COMMIT")

        # 3. Candidate due `now` rows, ordered: urgent -> needs_owner -> oldest.
        due_rows = _select_due_rows(c, now_iso, target_filter)
        if not due_rows:
            return {"status": "idle", "sent": [], "deferred": [], "recovered": p.recovered}

        # 4. Per-bot short reservation transaction -> COMMIT -> HTTP POST -> outcome commit.
        for bot in _order_bots(due_rows, t):
            claim = _reserve_bot(p, bot)
            if claim is None:
                continue
            _post_and_record(p, bot, claim)
    finally:
        c.close()

    return {"status": "ok", "sent": p.sent, "deferred": p.deferred, "recovered": p.recovered}


# ---------- probes & scheduler heartbeats ----------


def _load_expected_probes(root: Path, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    p = router_state_dir(root, cfg) / "expected-probes.json"
    try:
        d = json.loads(read_text(p))
        return d if isinstance(d, list) else []
    except (OSError, ValueError):
        return []


def _probe_row_problem(row: Any, now: dt.datetime) -> dict[str, Any] | None:
    """Classify one `probe_state` row as error, repeated failure, or stale; None when healthy."""
    pid = row["probe_id"]
    if row["last_status"] == "error":
        return {"probeId": pid, "bot": row["bot"], "status": "error", "detail": row["last_summary"]}
    if int(row["consecutive_failures"] or 0) >= 2:
        return {
            "probeId": pid,
            "bot": row["bot"],
            "status": row["last_status"],
            "detail": f"{row['consecutive_failures']} consecutive failures: {row['last_summary']}",
        }
    last_dt = parse_iso(row["last_run_at"])
    cadence = int(row["expected_cadence_min"] or 0)
    if cadence > 0 and last_dt is not None:
        age_min = (now - last_dt).total_seconds() / 60.0
        if age_min > cadence * PROBE_STALE_FACTOR:
            return {
                "probeId": pid,
                "bot": row["bot"],
                "status": "stale",
                "detail": f"last run {int(age_min)}m ago (cadence {cadence}m)",
            }
    return None


def _missing_probe_problems(
    root: Path,
    cfg: dict[str, Any],
    rslug: str,
    seen_ids: set[str],
    skip_set: set[str],
    now: dt.datetime,
) -> list[dict[str, Any]]:
    """Flag configured probes that never recorded a heartbeat and are past their grace period."""
    problems: list[dict[str, Any]] = []
    for exp in _load_expected_probes(root, cfg):
        if not isinstance(exp, dict):
            continue
        pid = str(exp.get("probeId") or "").strip()
        if not pid or pid in seen_ids or pid in skip_set:
            continue
        grace_dt = parse_iso(exp.get("graceUntil"))
        if grace_dt is not None and now < grace_dt:
            continue
        problems.append(
            {
                "probeId": pid,
                "bot": str(exp.get("bot") or rslug),
                "status": "missing",
                "detail": "configured probe has never recorded a heartbeat in probe_state",
            }
        )
    return problems


def _os_task_problem(task: dict[str, Any], rslug: str, now: dt.datetime) -> dict[str, Any] | None:
    """Flag an OS scheduler job that is broken, or a dispatch job that has not run in over 10 minutes."""
    tname = str(task.get("taskName") or "scheduled-task")
    state = str(task.get("state") or "").lower()
    rc = task.get("lastTaskResult")
    if state in ("disabled", "error", "missing", "inactive") or (isinstance(rc, int) and rc not in (0, 267009, 267011)):
        return {
            "probeId": tname,
            "bot": rslug,
            "status": "error",
            "detail": f"OS scheduler state={state or '?'} lastResult={rc}",
        }
    low_name = tname.lower()
    is_dispatch = (
        low_name.endswith("dispatch") or low_name.endswith(".dispatch.plist") or low_name.endswith("-dispatch.timer")
    )
    if is_dispatch and state in ("ready", "active") and (rc is None or rc == 0):
        lrt = parse_iso(task.get("lastRunTime"))
        if lrt is not None and lrt.year >= 2020:
            age_min = (now - lrt).total_seconds() / 60.0
            if age_min > 10.0:
                return {
                    "probeId": tname,
                    "bot": rslug,
                    "status": "stale",
                    "detail": f"{tname} last ran {int(age_min)}m ago",
                }
    return None


def _os_scheduler_problems(
    root: Path,
    cfg: dict[str, Any],
    rslug: str,
    schtasks_fn: Any,
    now: dt.datetime,
) -> list[dict[str, Any]]:
    """Check OS scheduler jobs when scheduler.mode is "os" (live status only if jobs were installed)."""
    problems: list[dict[str, Any]] = []
    # Default live OS scheduler check when scheduler.mode == "os" and jobs were installed for this workspace.
    active_sch_fn = schtasks_fn
    if (
        active_sch_fn is None
        and (cfg.get("scheduler") or {}).get("mode", "os") == "os"
        and (router_state_dir(root, cfg) / "scheduler-installed.json").is_file()
    ):
        from . import scheduler as _scheduler

        def _default_sch() -> list[dict[str, Any]]:
            return _scheduler.manage_scheduler(root, "status").get("tasks") or []

        active_sch_fn = _default_sch

    if active_sch_fn is not None and (cfg.get("scheduler") or {}).get("mode", "os") == "os":
        for task in active_sch_fn() or []:
            if not isinstance(task, dict):
                continue
            problem = _os_task_problem(task, rslug, now)
            if problem is not None:
                problems.append(problem)
    return problems


def check_probe_heartbeats(
    root: Path | str,
    now: dt.datetime,
    *,
    schtasks_fn=None,
    skip_probe_ids: set[str] | tuple[str, ...] = (),
) -> list[dict[str, Any]]:
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    skip_set = {str(x).strip() for x in skip_probe_ids if str(x).strip()}
    problems: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    try:
        c = bus.connect(bus.db_path(r), readonly=True)
    except sqlite3.Error as e:
        return [
            {"probeId": "bus.sqlite", "bot": rslug, "status": "error", "detail": f"bus unreadable: {type(e).__name__}"}
        ]

    rows = []
    if c is not None:
        try:
            rows = c.execute(
                """SELECT probe_id, bot, expected_cadence_min, last_run_at, last_status,
                          last_summary, consecutive_failures
                   FROM probe_state ORDER BY probe_id ASC"""
            ).fetchall()
        except sqlite3.Error as e:
            return [
                {
                    "probeId": "probe_state",
                    "bot": rslug,
                    "status": "error",
                    "detail": f"probe_state unreadable: {type(e).__name__}",
                }
            ]
        finally:
            c.close()

    for row in rows:
        pid = row["probe_id"]
        seen_ids.add(pid)
        if pid in skip_set:
            continue
        problem = _probe_row_problem(row, now)
        if problem is not None:
            problems.append(problem)

    problems.extend(_missing_probe_problems(r, cfg, rslug, seen_ids, skip_set, now))
    problems.extend(_os_scheduler_problems(r, cfg, rslug, schtasks_fn, now))
    return problems


# ---------- digest-gate & health-gate ----------


def _slot_recipe(cfg: dict[str, Any], slot: str) -> str:
    norm = normalize_hhmm(slot, field_name="slot")
    for item in (cfg.get("scheduler") or {}).get("digest_slots") or []:
        if isinstance(item, dict) and item.get("time"):
            try:
                if normalize_hhmm(str(item["time"])) == norm and item.get("id"):
                    return str(item["id"])
            except ValueError:
                pass
    return "DG-1"


def digest_expected_cadence_min(cfg: dict[str, Any]) -> int:
    """Compute max circular gap (in minutes) across configured digest slots (e.g., 1440 for 1 slot)."""
    mins: list[int] = []
    for item in (cfg.get("scheduler") or {}).get("digest_slots") or []:
        if isinstance(item, dict) and item.get("time"):
            try:
                hh, mm = _parse_hhmm(normalize_hhmm(str(item["time"])), 8)
                mins.append(hh * 60 + mm)
            except ValueError:
                pass
    unique = sorted(set(mins))
    if not unique:
        return 600
    if len(unique) == 1:
        return 1440
    gaps = [unique[i + 1] - unique[i] for i in range(len(unique) - 1)]
    gaps.append((1440 - unique[-1]) + unique[0])
    return max(gaps)


def _digest_preflight_error(
    exc: Exception,
    slot: str,
    *,
    rslug: str,
    cadence_min: int,
    t: dt.datetime,
    r: Path,
    t3_db: Path | None,
    dry_run: bool,
    dispatch_kwargs: dict[str, Any] | None,
) -> dict[str, Any]:
    """Record a failed digest preflight as a probe error and wake the router with an alert (not in dry-run)."""
    err_txt = f"{type(exc).__name__}: {exc}"
    disp_err = None
    if not dry_run:
        bus.probe_commit(
            probe_id="digest-gate",
            bot=rslug,
            expected_cadence_min=cadence_min,
            status="error",
            summary=f"slot {slot} preflight error: {err_txt[:120]}",
            alert_message={
                "from_bot": "probe:digest-gate",
                "to_bot": rslug,
                "slug": f"digest-err-{slot.replace(':', '')}",
                "kind": "alert",
                "wake": "now",
                "priority": "normal",
                "subject": f"Digest {slot} preflight failed",
                "headline": f"Digest {slot} preflight error: {err_txt[:120]}",
                "body": f"Zero-token preflight for digest slot `{slot}` failed:\n{err_txt[:800]}",
                "dedupe_key": f"digest-err:{t:%Y-%m-%d}:{slot}",
                "not_before": fmt_utc(t),
            },
            now=t,
            root=r,
        )
        disp_err = dispatch_once(only_bot=rslug, now=t, root=r, t3_db=t3_db, **(dispatch_kwargs or {}))
    return {"action": "error", "slot": slot, "detail": err_txt, "dispatch": disp_err}


def digest_gate(
    slot: str,
    *,
    title: str | None = None,
    dry_run: bool = False,
    now: dt.datetime | None = None,
    root: Path | str,
    t3_db: Path | None = None,
    dispatch_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-token digest preflight. Strictly read-only: never mutates digest-seen.json or digest.html."""
    from . import dashboard

    slot = normalize_hhmm(slot, field_name="slot")
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    cadence_min = digest_expected_cadence_min(cfg)
    t = now if now is not None else now_local(cfg)
    data = botd.collect_status(r, db_path=t3_db, skip_probes={"digest-gate"}, now=t)
    digest_title = title or f"Digest {slot}"
    recipe = _slot_recipe(cfg, slot)
    dkey = f"digest:{t:%Y-%m-%d}:{slot}"

    try:
        preflight = dashboard.run_digest_preflight(r, title=digest_title, slot=slot, status_data=data, now=t)
    except Exception as e:  # noqa: BLE001
        return _digest_preflight_error(
            e,
            slot,
            rslug=rslug,
            cadence_min=cadence_min,
            t=t,
            r=r,
            t3_db=t3_db,
            dry_run=dry_run,
            dispatch_kwargs=dispatch_kwargs,
        )

    if not preflight["hasContent"]:
        if not dry_run:
            bus.probe_commit(
                probe_id="digest-gate",
                bot=rslug,
                expected_cadence_min=cadence_min,
                status="ok",
                summary=f"slot {slot}: nothing to send",
                now=t,
                root=r,
            )
        return {"action": "skip", "slot": slot, "detail": "nothing to send"}

    summary = preflight["summary"]
    if dry_run:
        return {"action": "would_enqueue", "slot": slot, "recipe": recipe, "detail": summary}

    c_ro = bus.connect(bus.db_path(r), readonly=True)
    if c_ro is not None:
        try:
            existing = c_ro.execute(
                "SELECT id, status FROM messages WHERE LOWER(to_bot) = ? AND dedupe_key = ? AND status IN ('woken', 'acked') LIMIT 1",
                (rslug, dkey),
            ).fetchone()
        finally:
            c_ro.close()
        if existing is not None:
            bus.probe_commit(
                probe_id="digest-gate",
                bot=rslug,
                expected_cadence_min=cadence_min,
                status="ok",
                summary=f"slot {slot}: already {existing['status']} ({existing['id']})",
                now=t,
                root=r,
            )
            return {
                "action": "already_triggered",
                "slot": slot,
                "messageId": existing["id"],
                "status": existing["status"],
            }

    commit = bus.probe_commit(
        probe_id="digest-gate",
        bot=rslug,
        expected_cadence_min=cadence_min,
        status="ok",
        summary=f"slot {slot}: {summary}",
        alert_message={
            "from_bot": "probe:digest-gate",
            "to_bot": rslug,
            "slug": f"digest-{slot.replace(':', '')}",
            "kind": "gate",
            "wake": "now",
            "priority": "normal",
            "recipe": recipe,
            "subject": f"Digest {slot} ready",
            "headline": f"Digest {slot}: {summary}",
            "body": f"Scheduled digest slot `{slot}` has content ready ({summary}). Follow `{rslug}/tasks/{recipe}.md` and commit with `bus digest-commit`.",
            "dedupe_key": dkey,
        },
        now=t,
        root=r,
    )
    disp = dispatch_once(only_bot=rslug, now=t, root=r, t3_db=t3_db, **(dispatch_kwargs or {}))
    return {
        "action": "enqueued",
        "slot": slot,
        "recipe": recipe,
        "messageId": commit["emitted"]["id"] if commit["emitted"] else None,
        "dispatch": disp,
    }


def _rules_fingerprint(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for rel in ("shared/FRAMEWORK.md", "POLICY.md", "README.md"):
        p = root / rel
        if p.is_file():
            out[rel] = hashlib.sha256(p.read_bytes()).hexdigest()[:16]
    return out


def _read_health_baseline(r: Path) -> tuple[dict[str, Any], int, str]:
    """Read the previous health-gate baseline and dead-letter count; the error text is "" on success."""
    prev_base: dict[str, Any] = {}
    dead_count = 0
    bus_read_err = ""
    try:
        c_ro = bus.connect(bus.db_path(r), readonly=True)
        if c_ro is not None:
            try:
                row = c_ro.execute("SELECT baseline_json FROM probe_state WHERE probe_id = 'health-gate'").fetchone()
                if row and row["baseline_json"]:
                    parsed = json.loads(row["baseline_json"])
                    if isinstance(parsed, dict):
                        prev_base = parsed
                dead_count = c_ro.execute("SELECT COUNT(*) FROM messages WHERE status = 'dead'").fetchone()[0]
            finally:
                c_ro.close()
    except (sqlite3.Error, ValueError) as e:
        bus_read_err = f"{type(e).__name__}: {e}"
    return prev_base, dead_count, bus_read_err


def _notify_rules_changed(
    r: Path, rslug: str, changed_rules: list[str], cur_rules: dict[str, str], t: dt.datetime
) -> list[str]:
    """Send each worker bot a passive note that shared rule files changed; return the folders notified."""
    passive_notified: list[str] = []
    rules_hash = hashlib.sha256(json.dumps(cur_rules, sort_keys=True).encode()).hexdigest()[:10]
    for b in parse_registry(r / "registry.md"):
        folder = b["folder"].lower()
        if folder == rslug:
            continue
        bus.send_message(
            from_bot="probe:health-gate",
            to_bot=folder,
            slug="rules-updated",
            kind="fyi",
            wake="passive",
            priority="low",
            subject=f"Shared rules updated ({', '.join(changed_rules)})",
            headline=f"Re-read updated {', '.join(changed_rules)} on next run",
            body=f"Updated shared rule files: {', '.join(changed_rules)}. Review them at the start of your next turn.",
            dedupe_key=f"rules-changed:{rules_hash}",
            now=t,
            root=r,
            trusted_internal=True,
            refresh_snapshot=True,
        )
        passive_notified.append(folder)
    return passive_notified


def _health_reasons(
    data: dict[str, Any],
    *,
    dead_count: int,
    bus_read_err: str,
    t3_ver_change: tuple[str, str] | None,
    cands: list[dict[str, Any]],
    overdue_min: int,
    t: dt.datetime,
    r: Path,
) -> list[str]:
    """List every condition that needs the router's attention; empty means all green."""
    reasons: list[str] = []
    if not data.get("dbConnected"):
        reasons.append(f"T3 DB unavailable ({data.get('dbError') or 'missing'})")
    if data.get("busError") or bus_read_err:
        reasons.append(f"bus.sqlite error ({data.get('busError') or bus_read_err})")
    drift_cnt = int((data.get("tasksDrift") or {}).get("driftCount", 0))
    if drift_cnt:
        reasons.append(f"tasks-drift ({drift_cnt} issue(s))")
    if data.get("failedTasks"):
        reasons.append(f"{len(data['failedTasks'])} failed T3 task(s)")
    paused_wf = (data.get("workflows") or {}).get("paused") or []
    if paused_wf:
        reasons.append(f"{len(paused_wf)} paused durable workflow(s)")
    if data.get("staleInboxes"):
        reasons.append(f"{len(data['staleInboxes'])} stale bus inbox item(s)")
    if dead_count:
        reasons.append(f"{dead_count} dead bus message(s)")
    if data.get("failedProbes"):
        reasons.append(f"{len(data['failedProbes'])} probe/scheduler alert(s)")
    if t3_ver_change is not None:
        prev_t3_ver, cur_t3_ver = t3_ver_change
        reasons.append(f"T3 updated ({prev_t3_ver} -> {cur_t3_ver})")
    overdue_settle = [c for c in cands if int(c.get("idleMinutes", 0)) >= overdue_min]
    if overdue_settle:
        reasons.append(f"{len(overdue_settle)} quiet worker thread(s) unsettled >{overdue_min // 60}h")
    if t.day == 1 and not bus_read_err and not data.get("busError"):
        arch = bus.archive_bus(apply=False, now=t, root=r)
        if arch["eligible_messages"] or arch["eligible_wake_log"]:
            reasons.append(
                f"1st-of-month archive ready ({arch['eligible_messages']} msgs, {arch['eligible_wake_log']} wake_log)"
            )
    return reasons


def _queue_size_warnings(data: dict[str, Any], rslug: str, t: dt.datetime, r: Path) -> None:
    """Queue note-file size warnings for the router's next digest."""
    bus.send_message(
        from_bot="probe:health-gate",
        to_bot=rslug,
        slug="size-warnings",
        kind="fyi",
        wake="digest",
        priority="low",
        subject="Note file size warnings",
        headline=f"{len(data['sizeWarnings'])} file(s) over budget",
        body="\n".join(f"- {w}" for w in data["sizeWarnings"]),
        dedupe_key=f"size-warnings:{t:%Y-%m-%d}",
        now=t,
        root=r,
        trusted_internal=True,
        refresh_snapshot=False,
    )


def health_gate(
    *,
    dry_run: bool = False,
    now: dt.datetime | None = None,
    root: Path | str,
    t3_db: Path | None = None,
    t3_version_fn=None,
    schtasks_fn=None,
    dispatch_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Zero-token daily health check. Wakes router (`RT-1`) only when action is required."""
    r = Path(root)
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    t = now if now is not None else now_local(cfg)
    overdue_min = int((cfg.get("admission") or {}).get("overdue_settle_min", 720))

    data = botd.collect_status(
        r, db_path=t3_db, last_messages=True, skip_probes={"health-gate"}, now=t, schtasks_fn=schtasks_fn
    )
    if not dry_run:
        botd.persist_status(r, data, record_settle=True)
        botd.snapshot_all_bots(r, now=t, t3_db=t3_db)
    cands = (
        botd.compute_settle_candidates(r, data, now=t) if data.get("dbConnected") and not data.get("busError") else []
    )

    prev_base, dead_count, bus_read_err = _read_health_baseline(r)

    cur_rules = _rules_fingerprint(r)
    prev_rules = prev_base.get("rules")
    changed_rules = (
        sorted(k for k, v in cur_rules.items() if prev_rules.get(k) != v) if isinstance(prev_rules, dict) else []
    )

    passive_notified: list[str] = []
    if changed_rules and not dry_run and not bus_read_err:
        passive_notified = _notify_rules_changed(r, rslug, changed_rules, cur_rules, t)

    cur_t3_ver = (t3_version_fn or platform_ops.detect_t3_version)()
    prev_t3_ver = str(prev_base.get("t3Version") or "")
    t3_ver_changed = bool(cur_t3_ver and cur_t3_ver != "unknown" and prev_t3_ver and cur_t3_ver != prev_t3_ver)

    reasons = _health_reasons(
        data,
        dead_count=dead_count,
        bus_read_err=bus_read_err,
        t3_ver_change=(prev_t3_ver, cur_t3_ver) if t3_ver_changed else None,
        cands=cands,
        overdue_min=overdue_min,
        t=t,
        r=r,
    )

    # Size warnings ride the next digest rather than waking router immediately.
    if data.get("sizeWarnings") and not dry_run and not bus_read_err:
        _queue_size_warnings(data, rslug, t, r)

    new_baseline = {
        "rules": cur_rules,
        "t3Version": cur_t3_ver if cur_t3_ver and cur_t3_ver != "unknown" else prev_t3_ver,
    }

    if not reasons:
        if not dry_run and not bus_read_err:
            bus.probe_commit(
                probe_id="health-gate",
                bot=rslug,
                expected_cadence_min=1500,
                status="ok",
                summary="all checks green",
                baseline=new_baseline,
                now=t,
                root=r,
            )
        return {"action": "green", "reasons": [], "passiveNotified": passive_notified}

    if dry_run:
        return {"action": "would_wake", "reasons": reasons, "passiveNotified": passive_notified}

    if bus_read_err or data.get("busError"):
        return {"action": "bus_error", "reasons": reasons, "passiveNotified": passive_notified}

    commit = bus.probe_commit(
        probe_id="health-gate",
        bot=rslug,
        expected_cadence_min=1500,
        status="warn",
        summary="; ".join(reasons)[:220],
        baseline=new_baseline,
        alert_message={
            "from_bot": "probe:health-gate",
            "to_bot": rslug,
            "slug": "health-check",
            "kind": "gate",
            "wake": "now",
            "priority": "normal",
            "recipe": "RT-1",
            "subject": f"Daily health gate: {len(reasons)} item(s)",
            "headline": "; ".join(reasons)[:180],
            "body": "Daily health-gate flagged:\n" + "\n".join(f"- {x}" for x in reasons),
            "dedupe_key": f"health:{t:%Y-%m-%d}",
        },
        now=t,
        root=r,
    )
    disp = dispatch_once(only_bot=rslug, now=t, root=r, t3_db=t3_db, **(dispatch_kwargs or {}))
    return {
        "action": "woken",
        "reasons": reasons,
        "passiveNotified": passive_notified,
        "messageId": commit["emitted"]["id"] if commit["emitted"] else None,
        "dispatch": disp,
    }
