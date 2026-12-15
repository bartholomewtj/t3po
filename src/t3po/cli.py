"""Unified CLI for t3po (`python -I <workspace>/bin/t3po.py <command>` or `t3po <command>`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from . import __version__, botd, bus, dashboard, decisions, dispatch, memlog, platform_ops, scaffold, scheduler, tracker
from .config import find_workspace_root, load_config, secrets_dir_for
from .config import router_slug as cfg_router_slug
from .core import ensure_utf8_stdio, flag, normalize_hhmm


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))


def _read_body(inline_body: str | None, body_file: str | None) -> str:
    if body_file:
        if body_file == "-":
            return sys.stdin.read()
        return Path(body_file).read_text(encoding="utf-8-sig")
    return inline_body or ""


def _parse_items(raw: str) -> list[tuple[str, int]]:
    out: list[tuple[str, int]] = []
    for tok in (raw or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        if ":" not in tok:
            raise bus.BusError(f"expected id:rev in --items, got {tok!r}")
        mid, rev_s = tok.rsplit(":", 1)
        try:
            out.append((mid.strip(), int(rev_s.strip())))
        except ValueError as e:
            raise bus.BusError(f"invalid revision in {tok!r}") from e
    return out


def _default_slot_title(hhmm: str, used: set[str]) -> str:
    hh = int(hhmm.split(":", 1)[0])
    if hh < 12:
        cand = "Morning digest"
    elif hh < 17:
        cand = "Midday digest"
    else:
        cand = "Evening digest"
    if cand in used:
        return f"Digest {hhmm}"
    used.add(cand)
    return cand


def _parse_digest_slots(raw: str | None) -> list[dict[str, str]] | None:
    if raw is None:
        return None
    cleaned = raw.strip()
    if not cleaned or cleaned.lower() == "none":
        return []
    used_titles: set[str] = set()
    out: list[dict[str, str]] = []
    idx = 0
    for part in cleaned.split(","):
        tm = part.strip()
        if not tm:
            continue
        idx += 1
        custom_title = ""
        if "=" in tm:
            tm, custom_title = [x.strip() for x in tm.split("=", 1)]
        tm_norm = normalize_hhmm(tm, field_name="digest slot")
        ttl = custom_title or _default_slot_title(tm_norm, used_titles)
        out.append({"id": f"DG-{idx}", "time": tm_norm, "title": ttl})
    return out


def _add_version_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `version`: print engine and T3 runtime versions."""
    p_ver = sub.add_parser("version", parents=[common], help="Print t3po engine and T3 runtime versions")
    p_ver.add_argument("--json", action="store_true")


def _add_preflight_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `preflight`: prerequisite checks before init."""
    p_pre = sub.add_parser("preflight", parents=[common], help="Check Python, OS, timezone, and T3 Code prerequisites")
    p_pre.add_argument("--json", action="store_true")


def _add_doctor_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `doctor`: workspace health audit."""
    p_doc = sub.add_parser(
        "doctor", parents=[common], help="Audit workspace health, secrets, bus, drift, and scheduler"
    )
    p_doc.add_argument("--json", action="store_true")


def _add_init_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `init`: flags that seed a new workspace's config."""
    p_init = sub.add_parser("init", parents=[common], help="Initialize a new private non-git t3po workspace")
    p_init.add_argument("--owner", default="Owner", help="Your name (shown in policy and digests)")
    p_init.add_argument("--router-name", default="t3po", help="Display name for the router bot")
    p_init.add_argument("--router-slug", default="router", help="Folder slug for the router bot")
    p_init.add_argument(
        "--timezone", default="local", help="'local', IANA zone (e.g. America/New_York), or UTC offset (+10:00)"
    )
    p_init.add_argument("--scheduler-mode", choices=("os", "t3-only"), default="os")
    p_init.add_argument("--secrets-dir", default="", help="Directory outside workspace for webhook URL files")
    p_init.add_argument("--t3-env-id", default="", help="T3 environment ID for thread links")
    p_init.add_argument(
        "--no-shadow-default", action="store_true", help="Start newly added worker bots live instead of shadow mode"
    )
    p_init.add_argument("--no-auto-settle", action="store_true", help="Disable auto-settling quiet worker threads")
    p_init.add_argument("--no-quiet-hours", action="store_true")
    p_init.add_argument("--quiet-from", default="22:00")
    p_init.add_argument("--quiet-until", default="07:00")
    p_init.add_argument(
        "--digest-slots",
        default=None,
        help="Comma-separated HH:MM (or HH:MM=Title) list, or 'none', e.g. '08:30,13:00,18:30'",
    )
    p_init.add_argument("--health-time", default="07:30")
    p_init.add_argument("--concurrency-cap", type=int, default=2)
    p_init.add_argument("--force", action="store_true")
    p_init.add_argument("--json", action="store_true")


def _add_sync_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `sync`: regenerate managed bot files."""
    p_sync = sub.add_parser(
        "sync",
        parents=[common],
        help="Regenerate managed bot files (AGENTS.md, CLAUDE.md, t3.json, settings, registry)",
    )
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--json", action="store_true")


def _add_upgrade_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `upgrade`: refresh launcher, shared docs, and managed files."""
    p_upg = sub.add_parser(
        "upgrade", parents=[common], help="Upgrade workspace launcher, shared FRAMEWORK.md/README.md, and managed files"
    )
    p_upg.add_argument("--engine-path", default="")
    p_upg.add_argument("--dry-run", action="store_true")
    p_upg.add_argument("--json", action="store_true")


def _add_add_bot_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `add-bot`: worker bot identity, blueprint, and mail options."""
    p_add = sub.add_parser("add-bot", parents=[common], help="Add a worker bot ('emails' blueprint or 'custom')")
    p_add.add_argument("--slug", required=True)
    p_add.add_argument("--name", required=True)
    p_add.add_argument("--blueprint", choices=("emails", "custom"), default="custom")
    p_add.add_argument("--role", default="")
    p_add.add_argument("--scope", default="")
    p_add.add_argument("--not-my-job", default="")
    p_add.add_argument("--stay-quiet-when", default="")
    p_add.add_argument("--schedule", default="")
    p_add.add_argument("--shadow", default="", help="yes|no (defaults to config policy.shadow_mode_default)")
    p_add.add_argument(
        "--deny", action="append", default=[], help="Extra Claude Code permissions.deny pattern (repeatable)"
    )
    p_add.add_argument("--model", default="")
    p_add.add_argument("--use-tracker", action="store_true", help="Include state/tracker.md + HTML tracker script")
    p_add.add_argument("--email-address", default="")
    p_add.add_argument(
        "--mcp-provider",
        choices=("claude_ai_gmail", "google_gmail", "local_gmail", "custom", "none"),
        default="claude_ai_gmail",
    )
    p_add.add_argument("--custom-mcp-prefix", default="")
    p_add.add_argument("--triage-rules", default="")
    p_add.add_argument("--allow-drafts", action="store_true")
    p_add.add_argument("--force", action="store_true")
    p_add.add_argument("--json", action="store_true")


def _add_wire_bot_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `wire-bot`: live T3 IDs and per-bot overrides (None means unchanged)."""
    p_wire = sub.add_parser(
        "wire-bot",
        parents=[common],
        help="Record live T3 projectId, threadId, model, status, shadow, mail MCP, or task IDs",
    )
    p_wire.add_argument("--slug", required=True)
    p_wire.add_argument("--project-id", default=None)
    p_wire.add_argument("--thread-id", default=None)
    p_wire.add_argument("--model", default=None)
    p_wire.add_argument("--status", default=None)
    p_wire.add_argument("--shadow", default=None, help="yes|no")
    p_wire.add_argument(
        "--mcp-provider", choices=("claude_ai_gmail", "google_gmail", "local_gmail", "custom", "none"), default=None
    )
    p_wire.add_argument("--custom-mcp-prefix", default=None)
    p_wire.add_argument("--allow-drafts", default=None, help="yes|no")
    p_wire.add_argument("--wwake-task-id", default=None)
    p_wire.add_argument("--task-id", action="append", default=[], help="TASK_CODE=scheduledTaskId (repeatable)")
    p_wire.add_argument("--json", action="store_true")


def _add_remove_bot_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `remove-bot`: archive a worker bot."""
    p_rem = sub.add_parser(
        "remove-bot", parents=[common], help="Archive a worker bot folder and remove it from active config/registry"
    )
    p_rem.add_argument("--slug", required=True)
    p_rem.add_argument("--json", action="store_true")


def _add_secret_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `secret` and its `set-wake` / `check` subcommands."""
    p_sec = sub.add_parser(
        "secret", parents=[common], help="Manage webhook secret files outside the workspace (never printed)"
    )
    sec_sub = p_sec.add_subparsers(dest="sec_cmd", required=True)
    p_sw = sec_sub.add_parser("set-wake", parents=[common], help="Store a bot's W-WAKE webhook URL safely from stdin")
    p_sw.add_argument("--bot", required=True)
    p_sw.add_argument(
        "--stdin", action="store_true", required=True, help="Read URL from stdin so it never appears in process args"
    )
    p_sc = sec_sub.add_parser(
        "check", parents=[common], help="Check which bots have webhook URL secret files present (prints boolean only)"
    )
    p_sc.add_argument("--json", action="store_true")


def _add_bus_send_parser(bus_sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `bus send`: every field of an inter-bot message."""
    p_bs = bus_sub.add_parser("send", parents=[common], help="Send an inter-bot message")
    p_bs.add_argument("--from", dest="from_bot", required=True)
    p_bs.add_argument("--to", dest="to_bot", required=True)
    p_bs.add_argument("--slug", required=True)
    p_bs.add_argument("--kind", choices=bus.VALID_KINDS, default="fyi")
    p_bs.add_argument("--wake", choices=("auto", *bus.VALID_WAKES), default="auto")
    p_bs.add_argument("--priority", choices=bus.VALID_PRIORITIES, default="normal")
    p_bs.add_argument("--subject", default="")
    p_bs.add_argument("--headline", default=None)
    p_bs.add_argument("--body", default=None)
    p_bs.add_argument("--body-file", default=None)
    p_bs.add_argument("--reply-to", default=None)
    p_bs.add_argument("--needs-owner", action="store_true")
    p_bs.add_argument("--deadline", default=None)
    p_bs.add_argument("--owner-view", default="no")
    p_bs.add_argument("--approval", "--owner-approval", dest="approval", default=None)
    p_bs.add_argument("--dedupe-key", default=None)
    p_bs.add_argument("--not-before", default=None)
    p_bs.add_argument("--shadow", action="store_true")
    p_bs.add_argument("--chain-reason", default=None)
    p_bs.add_argument("--no-dispatch", action="store_true")
    p_bs.add_argument("--json", action="store_true")


def _add_bus_queue_parsers(bus_sub: Any, common: argparse.ArgumentParser) -> None:
    """Register the `bus` queue maintenance subcommands (inbox through stats)."""
    p_bi = bus_sub.add_parser("inbox", parents=[common], help="List pending/woken bus items for a bot")
    p_bi.add_argument("--bot", required=True)
    p_bi.add_argument("--no-passive", action="store_true")
    p_bi.add_argument("--count", action="store_true")
    p_bi.add_argument("--json", action="store_true")

    p_ba = bus_sub.add_parser("ack", parents=[common], help="Acknowledge a handled bus row (revision-checked)")
    p_ba.add_argument("--id", required=True)
    p_ba.add_argument("--revision", type=int, required=True)
    p_ba.add_argument("--bot", default=None)
    p_ba.add_argument("--status", choices=("acked", "blocked"), default="acked")
    p_ba.add_argument("--reason", default="")
    p_ba.add_argument("--json", action="store_true")

    p_bd = bus_sub.add_parser("dead", parents=[common], help="List dead-lettered bus rows")
    p_bd.add_argument("--json", action="store_true")

    p_bdd = bus_sub.add_parser("dismiss-dead", parents=[common], help="Dismiss a dead-lettered row (router only)")
    p_bdd.add_argument("--id", required=True)
    p_bdd.add_argument("--reason", required=True)
    p_bdd.add_argument("--json", action="store_true")

    p_brs = bus_sub.add_parser(
        "record-settled", parents=[common], help="Record settled quiet worker bots for the next digest"
    )
    p_brs.add_argument("--bots", required=True)
    p_brs.add_argument("--json", action="store_true")

    p_bdc = bus_sub.add_parser(
        "digest-commit", parents=[common], help="Commit delivered digest rows and append monthly log"
    )
    p_bdc.add_argument("--slot", required=True)
    p_bdc.add_argument("--items", default=None)
    p_bdc.add_argument("--ids", default=None)
    p_bdc.add_argument("--all-before", default=None)
    p_bdc.add_argument("--json", action="store_true")

    p_bar = bus_sub.add_parser(
        "archive", parents=[common], help="Dry-run or apply monthly archival of old acked/dead rows"
    )
    p_bar.add_argument("--days", type=int, default=30)
    p_bar.add_argument("--wake-log-days", type=int, default=60)
    p_bar.add_argument("--apply", action="store_true")
    p_bar.add_argument("--json", action="store_true")

    p_bst = bus_sub.add_parser("stats", parents=[common], help="Show bus queue and probe summary")
    p_bst.add_argument("--json", action="store_true")


def _add_bus_decision_parser(bus_sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `bus decision` and its owner-decision subcommands."""
    p_bdec = bus_sub.add_parser(
        "decision", parents=[common], help="Owner decisions: add, answer, outcome, withdraw, list, brief, view"
    )
    dec_sub = p_bdec.add_subparsers(dest="dec_cmd", required=True)

    p_da = dec_sub.add_parser("add", parents=[common], help="Save a decision question BEFORE showing a card")
    p_da.add_argument("--question", required=True)
    p_da.add_argument("--option", action="append", default=[])
    p_da.add_argument("--yes-means", required=True)
    p_da.add_argument("--deadline", default="")
    p_da.add_argument("--risky", action="store_true")
    p_da.add_argument("--key", default="")
    p_da.add_argument("--bot", default="")
    p_da.add_argument("--thread", default="")
    p_da.add_argument("--ref", default="")
    p_da.add_argument("--json", action="store_true")

    p_dn = dec_sub.add_parser("answer", parents=[common], help="Record the owner's exact answer")
    p_dn.add_argument("--id", required=True)
    g_ans = p_dn.add_mutually_exclusive_group(required=True)
    g_ans.add_argument("--answer", default=None)
    g_ans.add_argument("--answer-file", default=None)
    p_dn.add_argument("--via", required=True, choices=decisions.VIAS)
    p_dn.add_argument("--outcome", default="")
    p_dn.add_argument("--replace", action="store_true")
    p_dn.add_argument("--thread", default="")
    p_dn.add_argument("--ref", default="")
    p_dn.add_argument("--json", action="store_true")

    p_do = dec_sub.add_parser("outcome", parents=[common], help="Record what was done after an answer")
    p_do.add_argument("--id", required=True)
    p_do.add_argument("--outcome", required=True)
    p_do.add_argument("--json", action="store_true")

    p_dw = dec_sub.add_parser("withdraw", parents=[common], help="Withdraw a question that no longer needs an answer")
    p_dw.add_argument("--id", required=True)
    p_dw.add_argument("--reason", required=True)
    p_dw.add_argument("--json", action="store_true")

    p_dl = dec_sub.add_parser("list", parents=[common], help="List decisions (read-only)")
    p_dl.add_argument("--bot", default="")
    p_dl.add_argument("--all", action="store_true")
    p_dl.add_argument("--status", default="open", choices=(*decisions.STATUSES, "any"))
    p_dl.add_argument("--format", default="text", choices=("text", "json", "html", "line", "count"))
    p_dl.add_argument("--json", action="store_true")

    p_db = dec_sub.add_parser("brief", parents=[common], help="Bounded decision brief before acting on a typed reply")
    p_db.add_argument("--bot", default="")

    dec_sub.add_parser("view", parents=[common], help="Rewrite shared/pending-decisions.md from bus.sqlite")


def _add_bus_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `bus` and all of its nested subcommands."""
    p_bus = sub.add_parser("bus", parents=[common], help="SQLite message bus commands")
    bus_sub = p_bus.add_subparsers(dest="bus_cmd", required=True)
    _add_bus_send_parser(bus_sub, common)
    _add_bus_queue_parsers(bus_sub, common)
    # bus decision
    _add_bus_decision_parser(bus_sub, common)


def _add_decision_hook_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `decision-hook`: the prompt-submit hook entry point."""
    p_dh = sub.add_parser(
        "decision-hook", parents=[common], help="Fail-open UserPromptSubmit hook printing open decisions"
    )
    p_dh.add_argument("--bot", required=True)


def _add_botd_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `botd` and its status, drift, settle, and snapshot subcommands."""
    p_botd = sub.add_parser(
        "botd", parents=[common], help="Deterministic local status, drift, settle, and snapshot commands"
    )
    botd_sub = p_botd.add_subparsers(dest="botd_cmd", required=True)

    p_st = botd_sub.add_parser(
        "status", parents=[common], help="Collect live T3 + bus status, persist JSON, and refresh snapshots"
    )
    p_st.add_argument("--no-write", action="store_true")
    p_st.add_argument("--json", action="store_true")

    p_ci = botd_sub.add_parser(
        "check-inboxes", parents=[common], help="Report stale bus items and failed scheduled tasks"
    )
    p_ci.add_argument("--stale-minutes", type=int, default=120)
    p_ci.add_argument("--json", action="store_true")

    p_sc2 = botd_sub.add_parser(
        "settle-candidates", parents=[common], help="Fail-closed list of idle worker threads safe to settle"
    )
    p_sc2.add_argument("--min-idle-minutes", type=int, default=None)
    p_sc2.add_argument("--json", action="store_true")

    p_td = botd_sub.add_parser(
        "tasks-drift", parents=[common], help="Compare tasks/*.md against live T3 scheduled_tasks"
    )
    p_td.add_argument("--json", action="store_true")

    p_sn = botd_sub.add_parser("snapshot", parents=[common], help="Generate <bot>/state/journal-auto.md")
    p_sn.add_argument("--bot", required=True)
    p_sn.add_argument("--hook-output", action="store_true")
    p_sn.add_argument("--no-sync", action="store_true", help="Skip memlog sync")
    p_sn.add_argument("--json", action="store_true")

    p_sna = botd_sub.add_parser(
        "snapshot-all", parents=[common], help="Refresh journal-auto.md for all registered bots"
    )
    p_sna.add_argument("--json", action="store_true")


def _add_dispatch_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `dispatch`: one admission-gated wake pass."""
    p_disp = sub.add_parser("dispatch", parents=[common], help="Run one admission-gated wake dispatch pass")
    p_disp.add_argument("--dry-run", action="store_true")
    p_disp.add_argument("--bot", default=None)
    p_disp.add_argument("--json", action="store_true")


def _add_digest_gate_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `digest-gate`: zero-token digest preflight for one slot."""
    p_dg = sub.add_parser("digest-gate", parents=[common], help="Zero-token digest preflight gate")
    p_dg.add_argument("--slot", required=True)
    p_dg.add_argument("--title", default=None)
    p_dg.add_argument("--dry-run", action="store_true")
    p_dg.add_argument("--json", action="store_true")


def _add_health_gate_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `health-gate`: zero-token daily health check."""
    p_hg = sub.add_parser("health-gate", parents=[common], help="Zero-token daily health gate")
    p_hg.add_argument("--dry-run", action="store_true")
    p_hg.add_argument("--json", action="store_true")


def _add_dashboard_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `dashboard`: full dashboard or lean digest rendering."""
    p_dash = sub.add_parser(
        "dashboard", parents=[common], help="Refresh status and render full dashboard or lean digest HTML"
    )
    p_dash.add_argument("--title", default="")
    p_dash.add_argument("--view", choices=("full", "digest"), default="full")
    p_dash.add_argument("--slot", default="")
    p_dash.add_argument("--preflight", action="store_true")
    p_dash.add_argument("--if-changed", action="store_true")
    p_dash.add_argument("--out-dir", default="")
    p_dash.add_argument("--no-status-refresh", action="store_true")
    p_dash.add_argument("--json", action="store_true")


def _add_tracker_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `tracker`: markdown-table to interactive HTML."""
    p_tr = sub.add_parser("tracker", parents=[common], help="Render a markdown-table tracker into interactive HTML")
    p_tr.add_argument("--input", required=True)
    p_tr.add_argument("--output", required=True)
    p_tr.add_argument("--title", default=None)


def _add_log_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `log` and its sync, describe, search, read, and query subcommands."""
    p_log = sub.add_parser(
        "log",
        parents=[common],
        help="Per-bot isolated event log (L2) sync, describe, FTS5 search, read, and read-only SQL",
    )
    log_sub = p_log.add_subparsers(dest="log_cmd", required=True)

    p_lsy = log_sub.add_parser(
        "sync", parents=[common], help="Incrementally sync T3/bus/probe/archive history into per-bot events.sqlite"
    )
    p_lsy.add_argument("--bot", default="")
    p_lsy.add_argument("--all", action="store_true")
    p_lsy.add_argument("--json", action="store_true")

    p_lds = log_sub.add_parser(
        "describe", parents=[common], help="Show event counts, sources, types, schema, and date range"
    )
    p_lds.add_argument("--bot", default="")
    p_lds.add_argument("--json", action="store_true")

    p_lse = log_sub.add_parser(
        "search", parents=[common], help="Full-text FTS5 search over a bot's immutable event log"
    )
    p_lse.add_argument("query")
    p_lse.add_argument("--bot", default="")
    p_lse.add_argument("--source", default="")
    p_lse.add_argument("--type", dest="event_type", default="")
    p_lse.add_argument("--since", default="")
    p_lse.add_argument("--until", default="")
    p_lse.add_argument("--limit", type=int, default=20)
    p_lse.add_argument("--raw-fts", action="store_true")
    p_lse.add_argument("--json", action="store_true")

    p_lrd = log_sub.add_parser(
        "read", parents=[common], help="Read verbatim events by run_id, seq window, or recent count"
    )
    p_lrd.add_argument("--bot", default="")
    p_lrd.add_argument("--run", dest="run_id", default="")
    p_lrd.add_argument("--seq", type=int, default=None)
    p_lrd.add_argument("--window", type=int, default=5)
    p_lrd.add_argument("--recent", type=int, default=None)
    p_lrd.add_argument("--source", default="")
    p_lrd.add_argument("--json", action="store_true")

    p_lqu = log_sub.add_parser(
        "query", parents=[common], help="Run a strictly read-only SQL SELECT on a bot's events.sqlite"
    )
    p_lqu.add_argument("sql")
    p_lqu.add_argument("--bot", default="")
    p_lqu.add_argument("--limit", type=int, default=50)
    p_lqu.add_argument("--json", action="store_true")


def _add_scheduler_parser(sub: Any, common: argparse.ArgumentParser) -> None:
    """Register `scheduler`: OS background job management."""
    p_sch = sub.add_parser(
        "scheduler", parents=[common], help="Install, inspect, enable, disable, or remove OS background jobs"
    )
    p_sch.add_argument("action", choices=("install", "enable", "disable", "remove", "status", "plan"))
    p_sch.add_argument("--dry-run", action="store_true")
    p_sch.add_argument("--backend", choices=("auto", "windows", "macos", "systemd", "cron"), default="auto")
    p_sch.add_argument("--json", action="store_true")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--root", default=argparse.SUPPRESS, help="Workspace folder (defaults to T3PO_ROOT or nearest config.json)"
    )
    common.add_argument("--t3-db", default=argparse.SUPPRESS, help="Override path to T3 statev2.sqlite")

    ap = argparse.ArgumentParser(prog="t3po", description="t3po — Chief-of-Staff multi-bot engine for T3 Code")
    ap.add_argument("--root", default="", help="Workspace folder (defaults to T3PO_ROOT or nearest config.json)")
    ap.add_argument("--t3-db", default="", help="Override path to T3 statev2.sqlite")
    sub = ap.add_subparsers(dest="cmd", required=True)

    # version / preflight / doctor
    _add_version_parser(sub, common)
    _add_preflight_parser(sub, common)
    _add_doctor_parser(sub, common)

    # init / sync / upgrade
    _add_init_parser(sub, common)
    _add_sync_parser(sub, common)
    _add_upgrade_parser(sub, common)

    # add-bot / wire-bot / remove-bot
    _add_add_bot_parser(sub, common)
    _add_wire_bot_parser(sub, common)
    _add_remove_bot_parser(sub, common)

    # secret
    _add_secret_parser(sub, common)

    # bus
    _add_bus_parser(sub, common)

    # decision-hook (fail-open Claude Code UserPromptSubmit hook)
    _add_decision_hook_parser(sub, common)

    # botd
    _add_botd_parser(sub, common)

    # dispatch / digest-gate / health-gate
    _add_dispatch_parser(sub, common)
    _add_digest_gate_parser(sub, common)
    _add_health_gate_parser(sub, common)

    # dashboard / tracker
    _add_dashboard_parser(sub, common)
    _add_tracker_parser(sub, common)

    # log (per-bot L2 immutable event log + FTS5/SQL search)
    _add_log_parser(sub, common)

    # scheduler
    _add_scheduler_parser(sub, common)

    return ap


# ---------- command handlers ----------
# Each handler takes the parsed args, the resolved workspace root, and the optional T3 DB override, and returns
# the process exit code. Errors propagate to `main`, which maps them to exit codes.

_Handler = Callable[[argparse.Namespace, Path, Path | None], int]


def _run_decision_hook(a: argparse.Namespace) -> int:
    """Run the prompt-submit hook; always exit 0 so a failure never blocks the user's message."""
    # Strictly fail-open: Claude Code blocks the user's message on exit code 2.
    try:
        root_h = find_workspace_root(a.root or None)
        txt = decisions.run_hook(root_h, a.bot)
        if txt:
            print(txt)
    except BaseException:  # noqa: BLE001
        pass
    return 0


def _cmd_version(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Print engine and T3 runtime versions."""
    info = {"t3po": __version__, "t3Runtime": platform_ops.detect_t3_version()}
    if a.json:
        _print_json(info)
    else:
        print(f"t3po {info['t3po']} (T3 runtime: {info['t3Runtime']})")
    return 0


def _cmd_preflight(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Print prerequisite checks; always exits 0."""
    res = scaffold.run_preflight(root, t3_db=t3_db)
    if a.json:
        _print_json(res)
    else:
        print(
            f"t3po v{res['engineVersion']} | Python {res['platform']['python']} (ok={res['pythonOk']}) | OS {res['platform']['platform']}"
        )
        print(f"Local TZ: {res['localTimezone']['label']} ({res['localTimezone']['offset']})")
        print(
            f"T3 DB: {res['t3DbPath']} (found={res['t3DbFound']}) | T3 running={res['platform']['t3_running']} | version={res['platform']['t3_version']}"
        )
        print(f"Default secrets dir: {res['defaultSecretsDir']}")
    return 0


def _cmd_doctor(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Audit workspace health; exit 1 when issues are found."""
    res = scaffold.run_doctor(root, t3_db=t3_db)
    if a.json:
        _print_json(res)
    else:
        print(f"Doctor ({res['root']}): {'OK' if res['ok'] else 'ISSUES FOUND'}")
        print(
            f"  Bots: {res.get('botCount', 0)} | T3 DB: {res.get('t3Connected')} | Scheduler: {res.get('schedulerMode')} ({res.get('schedulerBackend')})"
        )
        for iss in res.get("issues") or []:
            print(f"  - ISSUE: {iss}")
        for w in res.get("sizeWarnings") or []:
            print(f"  - WARN: {w}")
    return 0 if res["ok"] else 1


def _cmd_init(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Create a new workspace from the `init` flags."""
    slots = _parse_digest_slots(a.digest_slots)
    res = scaffold.init_workspace(
        root,
        owner_name=a.owner,
        router_name=a.router_name,
        router_slug=a.router_slug,
        timezone=a.timezone,
        scheduler_mode=a.scheduler_mode,
        secrets_dir=a.secrets_dir or None,
        t3_db_path=str(t3_db) if t3_db else "",
        t3_env_id=a.t3_env_id,
        shadow_mode_default=not a.no_shadow_default,
        auto_settle=not a.no_auto_settle,
        quiet_hours_enabled=not a.no_quiet_hours,
        quiet_from=a.quiet_from,
        quiet_until=a.quiet_until,
        digest_slots=slots,
        health_time=a.health_time,
        concurrency_cap=a.concurrency_cap,
        force=a.force,
    )
    if a.json:
        _print_json(res)
    else:
        print(f"Initialized t3po workspace at {res['root']} (router: {res['router']})")
        for w in res.get("warnings") or []:
            print(f"WARNING: {w}", file=sys.stderr)
    return 0


def _cmd_sync(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Regenerate managed bot files and report per-file changes."""
    res = scaffold.sync_workspace(root, dry_run=a.dry_run)
    if a.json:
        _print_json(res)
    else:
        for line in res["changes"]:
            print(line)
        c = res["counts"]
        print(
            f"{'DRY RUN: ' if a.dry_run else ''}created {c['created']}, updated {c['updated']}, unchanged {c['unchanged']}"
        )
    return 0


def _cmd_upgrade(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Upgrade the workspace's launcher, shared docs, and managed files."""
    res = scaffold.upgrade_workspace(root, engine_path=a.engine_path or None, dry_run=a.dry_run)
    if a.json:
        _print_json(res)
    else:
        print(f"Upgraded {res['root']} ({res['fromVersion']} -> {res['toVersion']})")
    return 0


def _cmd_add_bot(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Add a worker bot; an empty --shadow defers to the config default."""
    sh = None if not a.shadow else flag(a.shadow)
    res = scaffold.add_bot(
        root,
        slug=a.slug,
        name=a.name,
        blueprint=a.blueprint,
        role=a.role,
        scope=a.scope,
        not_my_job=a.not_my_job,
        stay_quiet_when=a.stay_quiet_when,
        schedule=a.schedule,
        shadow=sh,
        deny=a.deny,
        model=a.model,
        use_tracker=a.use_tracker,
        email_address=a.email_address,
        mcp_provider=a.mcp_provider,
        custom_mcp_prefix=a.custom_mcp_prefix,
        triage_rules=a.triage_rules,
        allow_drafts=a.allow_drafts,
        force=a.force,
    )
    if a.json:
        _print_json(res)
    else:
        print(
            f"Added bot '{res['name']}' ({res['slug']}, blueprint={res['blueprint']}, status={res['status']}, shadow={res['shadow']})"
        )
    return 0


def _cmd_wire_bot(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Record live T3 IDs; omitted flags leave the stored value unchanged."""
    tmap: dict[str, str] = {}
    if a.wwake_task_id:
        tmap["W-WAKE"] = a.wwake_task_id
    for pair in a.task_id:
        if "=" not in pair:
            raise ValueError(f"--task-id expects CODE=ID, got {pair!r}")
        k, v = pair.split("=", 1)
        tmap[k.strip()] = v.strip()
    sh = None if a.shadow is None else flag(a.shadow)
    ad = None if a.allow_drafts is None else flag(a.allow_drafts)
    res = scaffold.wire_bot(
        root,
        slug=a.slug,
        project_id=a.project_id,
        thread_id=a.thread_id,
        model=a.model,
        status=a.status,
        shadow=sh,
        mcp_provider=a.mcp_provider,
        custom_mcp_prefix=a.custom_mcp_prefix,
        allow_drafts=ad,
        task_updates=tmap,
    )
    if a.json:
        _print_json(res)
    else:
        print(f"Wired bot '{res['slug']}' (tasks updated: {', '.join(res['updatedTasks']) or 'none'})")
    return 0


def _cmd_remove_bot(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Archive a worker bot and drop it from active config."""
    res = scaffold.remove_bot(root, slug=a.slug)
    if a.json:
        _print_json(res)
    else:
        print(f"Removed bot '{res['slug']}' (archived to {res['archivedTo'] or 'n/a'})")
    return 0


def _cmd_secret(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Store or check webhook secret files; `check` exits 1 if any bot is missing one."""
    cfg = load_config(root)
    sdir = secrets_dir_for(cfg)
    if a.sec_cmd == "set-wake":
        raw = sys.stdin.read()
        url = platform_ops.validate_webhook_url(raw)
        p = platform_ops.secret_wake_path(a.bot, sdir)
        platform_ops.write_secret_file(p, url)
        print(f"Saved wake URL secret for '{a.bot.lower()}' at {p} (value redacted)")
        return 0
    if a.sec_cmd == "check":
        res = {slug: (platform_ops.load_webhook_url(slug, sdir) is not None) for slug in sorted(cfg.get("bots") or {})}
        if a.json:
            _print_json({"secretsDir": str(sdir), "present": res})
        else:
            for slug, ok in res.items():
                print(f"  {slug:18} {'OK' if ok else 'MISSING'}")
        return 0 if all(res.values()) else 1
    return 0


# ---------- bus ----------


def _bus_send(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Send a bus message, then try an immediate targeted dispatch when it wakes `now`."""
    body_txt = _read_body(a.body, a.body_file)
    res = bus.send_message(
        from_bot=a.from_bot,
        to_bot=a.to_bot,
        slug=a.slug,
        kind=a.kind,
        wake=a.wake,
        priority=a.priority,
        subject=a.subject,
        headline=a.headline,
        body=body_txt,
        reply_to=a.reply_to,
        needs_owner=a.needs_owner,
        deadline_at=a.deadline,
        owner_view=flag(a.owner_view),
        owner_approval=a.approval,
        shadow=a.shadow,
        dedupe_key=a.dedupe_key,
        not_before=a.not_before,
        chain_reason=a.chain_reason,
        root=root,
    )
    if not a.no_dispatch and res["wake"] == "now":
        # Best-effort immediate targeted dispatch (honors coalescing not_before & all gates).
        try:
            res["dispatch"] = dispatch.dispatch_once(only_bot=res["to"], root=root, t3_db=t3_db)
        except Exception:  # noqa: BLE001
            pass
    if a.json:
        _print_json(res)
    else:
        print(f"{res['id']} (rev={res['revision']}, wake={res['wake']}, to={res['to']})")
    return 0


def _bus_inbox(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """List a bot's inbox as a count, JSON, or text."""
    items = bus.inbox_messages(a.bot, root=root, include_passive=not a.no_passive)
    if a.count:
        print(len(items))
    elif a.json:
        _print_json(items)
    else:
        print(bus.format_inbox_text(a.bot, items), end="")
    return 0


def _bus_ack(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Acknowledge a bus row at the expected revision."""
    res = bus.ack_message(
        msg_id=a.id,
        revision=a.revision,
        bot=a.bot,
        status=a.status,
        reason=a.reason,
        root=root,
    )
    if a.json:
        _print_json(res)
    else:
        print(f"acked {res['id']} (rev={res['revision']}, status={res['status']})")
    return 0


def _bus_dead(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """List dead-lettered rows."""
    rows = bus.list_dead_messages(root=root)
    if a.json:
        _print_json(rows)
    else:
        if not rows:
            print("No dead messages.")
        for row in rows:
            print(f"{row['id']} -> {row['to_bot']} ({row.get('ack_reason') or 'dead'})")
    return 0


def _bus_dismiss_dead(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Dismiss one dead-lettered row."""
    res = bus.dismiss_dead_message(msg_id=a.id, reason=a.reason, root=root)
    if a.json:
        _print_json(res)
    else:
        print(f"dismissed {res['id']} (remaining router dead: {res['remaining_router_dead']})")
    return 0


def _bus_record_settled(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Record settled quiet bots for the next digest."""
    res = bus.record_settled(a.bots, root=root)
    if a.json:
        _print_json(res)
    else:
        print(f"recorded settled: {res['id']}")
    return 0


def _bus_digest_commit(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Commit delivered digest rows selected by --items, --ids, or --all-before."""
    digest_items = _parse_items(a.items) if a.items else None
    ids = [x.strip() for x in a.ids.split(",") if x.strip()] if a.ids else None
    res = bus.commit_digest(slot=a.slot, items=digest_items, ids=ids, all_before=a.all_before, root=root)
    if a.json:
        _print_json(res)
    else:
        print(f"committed {res['count']} digest item(s) for slot {res['slot']}")
    return 0


def _bus_archive(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Dry-run or apply archival of old rows."""
    res = bus.archive_bus(days=a.days, wake_log_days=a.wake_log_days, apply=a.apply, root=root)
    if a.json:
        _print_json(res)
    else:
        print(
            f"{'APPLIED' if res['applied'] else 'DRY-RUN'}: {res['eligible_messages']} messages, {res['eligible_wake_log']} wake_log rows"
        )
    return 0


def _bus_stats(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Print the bus queue summary."""
    res = bus.bus_stats(root=root)
    if a.json:
        _print_json(res)
    else:
        print(
            f"Bus exists={res['exists']} | status={res['by_status']} | unsent_digest={res['unsent_digest']} | dead={res['dead']}"
        )
    return 0


# ---------- bus decision ----------


def _decision_add(a: argparse.Namespace, root: Path, cfg: dict[str, Any]) -> int:
    """Save a decision question, warning when an open duplicate differs or it was answered before."""
    d = decisions.add_decision(
        root,
        question=a.question,
        options=a.option,
        yes_means=a.yes_means,
        deadline=a.deadline or None,
        risky=a.risky,
        key=a.key,
        bot=a.bot or None,
        thread=a.thread or None,
        ref=a.ref or None,
        env=True,
    )
    if a.json:
        _print_json(d)
    else:
        print(f"{d['did']} {'already open' if d['existing'] else 'saved'} ({d['bot']})")
    if d["differs"]:
        print(
            f"WARNING: {d['did']} is open with different wording, options, or deadline and was NOT changed.",
            file=sys.stderr,
        )
    if d["priorAnswer"]:
        print(
            f"NOTE: this question was previously answered as {d['priorAnswer']}. Check that row before asking again.",
            file=sys.stderr,
        )
    return 0


def _decision_answer(a: argparse.Namespace, root: Path, cfg: dict[str, Any]) -> int:
    """Record the owner's answer; exit 4 when it was already answered and nothing changed."""
    words = a.answer if a.answer is not None else _read_body(None, a.answer_file)
    d = decisions.answer_decision(
        root,
        decision_id=a.id,
        answer=words,
        via=a.via,
        thread=a.thread or None,
        ref=a.ref or None,
        outcome=a.outcome,
        replace=a.replace,
        env=True,
    )
    if d["alreadyAnswered"]:
        if a.json:
            _print_json(d)
        else:
            print(decisions.list_text([d], f"{d['did']} was already answered; nothing changed", cfg))
        return 4
    if a.json:
        _print_json(d)
    else:
        print(f"answered: {d['did']}" + ("" if d.get("outcome") else " (record outcome when done)"))
    return 0


def _decision_outcome(a: argparse.Namespace, root: Path, cfg: dict[str, Any]) -> int:
    """Record what was done after an answer."""
    d = decisions.set_outcome(root, decision_id=a.id, outcome=a.outcome)
    if a.json:
        _print_json(d)
    else:
        print(f"outcome saved: {d['did']}")
    return 0


def _decision_withdraw(a: argparse.Namespace, root: Path, cfg: dict[str, Any]) -> int:
    """Withdraw a question that no longer needs an answer."""
    d = decisions.withdraw_decision(root, decision_id=a.id, reason=a.reason)
    if a.json:
        _print_json(d)
    else:
        print(("already withdrawn: " if d["alreadyWithdrawn"] else "withdrawn: ") + d["did"])
    return 0


def _decision_view(a: argparse.Namespace, root: Path, cfg: dict[str, Any]) -> int:
    """Rewrite the pending-decisions view file."""
    print(decisions.write_view(root))
    return 0


def _decision_brief(root: Path, bot_slug: str) -> int:
    """Print the bounded decision brief for one bot (a bot is required)."""
    if not bot_slug:
        raise bus.BusError("--bot <slug> is required when running outside a bot folder")
    print(decisions.brief_text(root, bot_slug) or f"No open or recently answered questions for {bot_slug}.")
    return 0


def _decision_list(a: argparse.Namespace, root: Path, cfg: dict[str, Any], bot_slug: str) -> int:
    """List decisions for one bot or all bots in the requested format."""
    if not a.all and not bot_slug:
        raise bus.BusError("--bot <slug> or --all is required when running outside a bot folder")
    rows = decisions.fetch_decisions(root, bot=None if a.all else bot_slug, status=a.status) or []
    fmt = "json" if a.json else a.format
    if fmt == "json":
        _print_json(rows)
    elif fmt == "html":
        print(decisions.html_list(rows, cfg, show_bot=a.all))
    elif fmt == "line":
        print(decisions.line_text(rows, cfg))
    elif fmt == "count":
        print(len(rows))
    else:
        print(decisions.list_text(rows, f"{'All' if a.all else bot_slug} decisions ({a.status})", cfg))
    return 0


_DecisionHandler = Callable[[argparse.Namespace, Path, dict[str, Any]], int]

_DECISION_COMMANDS: dict[str, _DecisionHandler] = {
    "add": _decision_add,
    "answer": _decision_answer,
    "outcome": _decision_outcome,
    "withdraw": _decision_withdraw,
    "view": _decision_view,
}


def _bus_decision(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Route `bus decision` subcommands; `brief` and `list` resolve the bot from --bot or the cwd."""
    cfg = load_config(root)
    handler = _DECISION_COMMANDS.get(a.dec_cmd)
    if handler is not None:
        return handler(a, root, cfg)
    bot_slug = a.bot.strip().lower() or (bus.detect_cwd_bot(None, root, cfg=cfg) or "")
    if a.dec_cmd == "brief":
        return _decision_brief(root, bot_slug)
    return _decision_list(a, root, cfg, bot_slug)


_BUS_COMMANDS: dict[str, _Handler] = {
    "send": _bus_send,
    "inbox": _bus_inbox,
    "ack": _bus_ack,
    "dead": _bus_dead,
    "dismiss-dead": _bus_dismiss_dead,
    "record-settled": _bus_record_settled,
    "digest-commit": _bus_digest_commit,
    "archive": _bus_archive,
    "stats": _bus_stats,
    "decision": _bus_decision,
}


def _cmd_bus(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Route `bus` subcommands."""
    handler = _BUS_COMMANDS.get(a.bus_cmd)
    return handler(a, root, t3_db) if handler is not None else 0


# ---------- botd ----------


def _botd_status(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Collect status (persisting it unless --no-write); exit DB_EXIT when T3 is unreachable."""
    data = botd.collect_status(root, db_path=t3_db)
    if not a.no_write:
        botd.persist_status(root, data)
        botd.snapshot_all_bots(root, t3_db=t3_db)
    if a.json:
        _print_json(data)
    else:
        if not data["dbConnected"]:
            print(f"WARNING: {data['dbError']}")
        for b in data["bots"]:
            print(
                f"{b['name']:18} {b['status']:10} pending_now={len(b['pendingInbox'])} failed_tasks={len(b['failedTasks'])}"
            )
        print(f"tasks-drift: {data['tasksDrift']['driftCount']} | size-warnings: {len(data['sizeWarnings'])}")
    return 0 if data["dbConnected"] else botd.DB_EXIT


def _botd_check_inboxes(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Report stale inbox items and failed tasks; exit DB_EXIT when T3 is unreachable."""
    data = botd.collect_status(root, db_path=t3_db, stale_minutes=a.stale_minutes)
    res = {
        "dbConnected": data["dbConnected"],
        "staleInboxes": data["staleInboxes"],
        "failedTasks": data["failedTasks"],
        "tasksDrift": data["tasksDrift"]["driftCount"],
        "sizeWarnings": data["sizeWarnings"],
    }
    if a.json:
        _print_json(res)
    else:
        print(f"stale={len(res['staleInboxes'])} failedTasks={len(res['failedTasks'])} drift={res['tasksDrift']}")
    return 0 if data["dbConnected"] else botd.DB_EXIT


def _botd_settle_candidates(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """List idle worker threads safe to settle; fail closed (DB_EXIT, no candidates) without T3."""
    data = botd.collect_status(root, db_path=t3_db, last_messages=True)
    if not data["dbConnected"]:
        if a.json:
            _print_json({"dbConnected": False, "error": data["dbError"], "candidates": []})
        else:
            print(f"WARNING: {data['dbError']}")
        return botd.DB_EXIT
    cands = botd.compute_settle_candidates(root, data, min_idle_minutes=a.min_idle_minutes)
    if a.json:
        _print_json(cands)
    else:
        if not cands:
            print("No settle candidates.")
        for c in cands:
            print(f"{c['name']} ({c['folder']}): idle {c['idleMinutes']}m — {c['reason']} (clipped={c['clipped']})")
    return 0


def _botd_tasks_drift(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Compare task files with live scheduled tasks; exit DRIFT_EXIT on drift, DB_EXIT without T3."""
    data = botd.collect_status(root, db_path=t3_db)
    drift = data["tasksDrift"]
    if a.json:
        _print_json(drift)
    else:
        if not drift["dbConnected"]:
            print(f"WARNING: {data['dbError']}")
        elif drift["driftCount"] == 0:
            print("tasks-drift: 0 (clean)")
        else:
            for it in drift["items"]:
                print(f"DRIFT [{it['kind']}] {it['file']}: {it['detail']}")
    if not drift["dbConnected"]:
        return botd.DB_EXIT
    return 0 if drift["driftCount"] == 0 else botd.DRIFT_EXIT


def _botd_snapshot(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Write one bot's snapshot; a worker folder may only snapshot itself."""
    cfg = load_config(root)
    rslug = cfg_router_slug(cfg)
    cwd_bot = memlog.detect_cwd_bot(root, cfg)
    if cwd_bot is not None and cwd_bot != rslug and cwd_bot != a.bot.strip().lower():
        raise memlog.MemlogError(f"worker folder {cwd_bot!r} cannot snapshot bot {a.bot!r}")
    res = botd.write_snapshot(root, a.bot, hook_output=a.hook_output, sync_memlog=not a.no_sync, t3_db=t3_db)
    if a.hook_output:
        _print_json(res["hookJson"])
    elif a.json:
        _print_json(res)
    else:
        print(res["path"])
    return 0


def _botd_snapshot_all(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Refresh every bot's snapshot; refused from inside a worker folder."""
    cfg = load_config(root)
    rslug = cfg_router_slug(cfg)
    cwd_bot = memlog.detect_cwd_bot(root, cfg)
    if cwd_bot is not None and cwd_bot != rslug:
        raise memlog.MemlogError(f"worker folder {cwd_bot!r} cannot run snapshot-all")
    snaps = botd.snapshot_all_bots(root, t3_db=t3_db)
    if a.json:
        _print_json(snaps)
    else:
        print(f"Refreshed {len(snaps)} snapshot(s)")
    return 0


_BOTD_COMMANDS: dict[str, _Handler] = {
    "status": _botd_status,
    "check-inboxes": _botd_check_inboxes,
    "settle-candidates": _botd_settle_candidates,
    "tasks-drift": _botd_tasks_drift,
    "snapshot": _botd_snapshot,
    "snapshot-all": _botd_snapshot_all,
}


def _cmd_botd(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Route `botd` subcommands."""
    handler = _BOTD_COMMANDS.get(a.botd_cmd)
    return handler(a, root, t3_db) if handler is not None else 0


# ---------- log ----------


def _log_sync(a: argparse.Namespace, root: Path, t3_db: Path | None, cfg: dict[str, Any], rslug: str) -> int:
    """Sync one bot's event log, or all bots' with --all (refused from inside a worker folder)."""
    if a.all:
        cwd_bot = memlog.detect_cwd_bot(root, cfg)
        if cwd_bot is not None and cwd_bot != rslug:
            raise memlog.MemlogError(f"worker folder {cwd_bot!r} cannot run --all; use --bot {cwd_bot}")
        synced = memlog.sync_all(root, t3_db=t3_db)
        if a.json:
            _print_json(synced)
        else:
            for item in synced:
                w = sum(item["written"].values())
                print(
                    f"{item['bot']:15} | events={item['totals']['events']:5} | runs={item['totals']['runs']:4} | +{w} updated"
                )
    else:
        slug = memlog.resolve_and_verify_bot(root, a.bot or None)
        res = memlog.sync_bot(root, slug, t3_db=t3_db)
        if a.json:
            _print_json(res)
        else:
            w = sum(res["written"].values())
            print(f"{res['bot']}: events={res['totals']['events']}, runs={res['totals']['runs']} (+{w} updated)")
    return 0


def _log_describe(a: argparse.Namespace, root: Path, cfg: dict[str, Any], slug: str) -> int:
    """Summarize a bot's event log."""
    res = memlog.describe_bot(root, slug)
    if a.json:
        _print_json(res)
    else:
        dr = res["dateRange"]
        print(f"Event log for `{slug}` ({res['dbPath']})")
        print(
            f"  Total: {res['totalEvents']} events, {res['totalRuns']} runs | FTS5: {res['fts5Enabled']} | Last sync: {res['lastSyncAt']}"
        )
        print(f"  Span:  {dr['earliest'] or '?'} .. {dr['latest'] or '?'}")
        print(f"  Sources: {res['bySource']}")
        print(f"  Top types: {res['byEventType']}")
    return 0


def _log_search(a: argparse.Namespace, root: Path, cfg: dict[str, Any], slug: str) -> int:
    """Full-text search a bot's event log and print fenced hits."""
    res = memlog.search_events(
        root,
        slug,
        a.query,
        source=a.source or None,
        event_type=a.event_type or None,
        since=a.since or None,
        until=a.until or None,
        limit=a.limit,
        raw_fts=a.raw_fts,
    )
    if a.json:
        _print_json(res)
    else:
        blocks = [
            f"seq={h['seq']} | {memlog.fmt_local_short(h['occurred_at'], cfg)} | {h['source']}/{h['event_type']} | bot={h['bot']} | actor={h['actor']} | run={h['run_id'] or '-'}\n"
            f"Title: {h['title']}\nSnippet: {h['snippet']}"
            for h in res["hits"]
        ]
        print(memlog.format_fenced_text(f"Search `{slug}` for {a.query!r}: {res['count']} hit(s)", blocks))
    return 0


def _log_read(a: argparse.Namespace, root: Path, cfg: dict[str, Any], slug: str) -> int:
    """Print verbatim events by run, seq window, or recent count."""
    res = memlog.read_events(
        root,
        slug,
        run_id=a.run_id or None,
        seq=a.seq,
        window=a.window,
        recent=a.recent,
        source=a.source or None,
    )
    if a.json:
        _print_json(res)
    else:
        blocks = [
            f"seq={e['seq']} | {memlog.fmt_local_short(e['occurred_at'], cfg)} | {e['source']}/{e['event_type']} | bot={e['bot']} | actor={e['actor']} | run={e['run_id'] or '-'}\n"
            f"Title: {e['title']}\n{e['body']}"
            for e in res["events"]
        ]
        print(memlog.format_fenced_text(f"Read `{slug}` ({res['mode']}): {res['count']} event(s)", blocks))
    return 0


def _log_query(a: argparse.Namespace, root: Path, cfg: dict[str, Any], slug: str) -> int:
    """Run a read-only SQL query on a bot's event log."""
    res = memlog.query_events(root, slug, a.sql, limit=a.limit)
    if a.json:
        _print_json(res)
    else:
        blocks = [json.dumps(row, ensure_ascii=False, default=str) for row in res["rows"]]
        suffix = " (truncated)" if res["truncated"] else ""
        print(memlog.format_fenced_text(f"SQL `{slug}`: {res['count']} row(s){suffix}", blocks))
    return 0


_LogHandler = Callable[[argparse.Namespace, Path, dict[str, Any], str], int]

_LOG_READ_COMMANDS: dict[str, _LogHandler] = {
    "describe": _log_describe,
    "search": _log_search,
    "read": _log_read,
    "query": _log_query,
}


def _cmd_log(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Route `log` subcommands; read commands first resolve and verify the target bot."""
    cfg = load_config(root)
    rslug = cfg_router_slug(cfg)
    if a.log_cmd == "sync":
        return _log_sync(a, root, t3_db, cfg, rslug)

    slug = memlog.resolve_and_verify_bot(root, a.bot or None)
    handler = _LOG_READ_COMMANDS.get(a.log_cmd)
    return handler(a, root, cfg, slug) if handler is not None else 0


# ---------- dispatch / gates / rendering / scheduler ----------


def _cmd_dispatch(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Run one wake dispatch pass."""
    res = dispatch.dispatch_once(dry_run=a.dry_run, only_bot=a.bot, root=root, t3_db=t3_db)
    if a.json:
        _print_json(res)
    else:
        print(f"dispatch: status={res['status']} sent={len(res['sent'])} deferred={len(res['deferred'])}")
    return 0


def _cmd_digest_gate(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Run the digest preflight gate for one slot."""
    res = dispatch.digest_gate(a.slot, title=a.title, dry_run=a.dry_run, root=root, t3_db=t3_db)
    if a.json:
        _print_json(res)
    else:
        print(f"digest-gate ({a.slot}): {res['action']} — {res.get('detail', '')}")
    return 0


def _cmd_health_gate(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Run the daily health gate."""
    res = dispatch.health_gate(dry_run=a.dry_run, root=root, t3_db=t3_db)
    if a.json:
        _print_json(res)
    else:
        print(f"health-gate: {res['action']} (reasons={len(res.get('reasons', []))})")
    return 0


def _cmd_dashboard(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Refresh status (persisting it unless --preflight) and render; exit with the renderer's code."""
    cfg = load_config(root)
    title = a.title or f"{cfg['router']['name']} dashboard"
    out_dir = Path(a.out_dir) if a.out_dir else None
    st_data = None
    if not a.no_status_refresh:
        st_data = botd.collect_status(root, db_path=t3_db)
        if not a.preflight:
            botd.persist_status(root, st_data, state_dir=out_dir)
            if out_dir is None:
                botd.snapshot_all_bots(root, t3_db=t3_db)
    res = dashboard.render_dashboard(
        root,
        title=title,
        view=a.view,
        slot=a.slot,
        preflight=a.preflight,
        if_changed=a.if_changed,
        out_dir=out_dir,
        status_data=st_data,
    )
    if a.json:
        _print_json(res)
    else:
        print(res.get("outputPath") or res.get("summary"))
    return int(res["exitCode"])


def _cmd_tracker(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Render a markdown tracker to HTML and print the output path."""
    out = tracker.render_tracker_file(a.input, a.output, title=a.title)
    print(out)
    return 0


def _cmd_scheduler(a: argparse.Namespace, root: Path, t3_db: Path | None) -> int:
    """Manage OS background jobs and print the most specific detail available."""
    res = scheduler.manage_scheduler(root, a.action, dry_run=a.dry_run, backend=a.backend)
    if a.json:
        _print_json(res)
    else:
        print(f"scheduler {a.action} ({res.get('backend')}): mode={res.get('mode')}")
        if res.get("preview") and isinstance(res["preview"], str):
            print(res["preview"])
        elif res.get("files"):
            for f in res["files"]:
                print(f"  - {f}")
        elif res.get("output"):
            print(res["output"])
        elif res.get("detail"):
            print(res["detail"])
    return 0


_COMMANDS: dict[str, _Handler] = {
    "version": _cmd_version,
    "preflight": _cmd_preflight,
    "doctor": _cmd_doctor,
    "init": _cmd_init,
    "sync": _cmd_sync,
    "upgrade": _cmd_upgrade,
    "add-bot": _cmd_add_bot,
    "wire-bot": _cmd_wire_bot,
    "remove-bot": _cmd_remove_bot,
    "secret": _cmd_secret,
    "bus": _cmd_bus,
    "botd": _cmd_botd,
    "log": _cmd_log,
    "dispatch": _cmd_dispatch,
    "digest-gate": _cmd_digest_gate,
    "health-gate": _cmd_health_gate,
    "dashboard": _cmd_dashboard,
    "tracker": _cmd_tracker,
    "scheduler": _cmd_scheduler,
}


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.cmd == "decision-hook":
        return _run_decision_hook(a)
    root = find_workspace_root(a.root or None)
    t3_db = Path(a.t3_db).expanduser() if a.t3_db else None

    try:
        handler = _COMMANDS.get(a.cmd)
        if handler is None:
            return 0
        return handler(a, root, t3_db)
    except (bus.BusError, memlog.MemlogError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return e.exit_code
    except (ValueError, FileExistsError, RuntimeError, OSError, subprocess.CalledProcessError, sqlite3.Error) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
