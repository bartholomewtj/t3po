"""Unified CLI for t3po (`python -I <workspace>/bin/t3po.py <command>` or `t3po <command>`)."""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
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
    p_ver = sub.add_parser("version", parents=[common], help="Print t3po engine and T3 runtime versions")
    p_ver.add_argument("--json", action="store_true")

    p_pre = sub.add_parser("preflight", parents=[common], help="Check Python, OS, timezone, and T3 Code prerequisites")
    p_pre.add_argument("--json", action="store_true")

    p_doc = sub.add_parser(
        "doctor", parents=[common], help="Audit workspace health, secrets, bus, drift, and scheduler"
    )
    p_doc.add_argument("--json", action="store_true")

    # init / sync / upgrade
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

    p_sync = sub.add_parser(
        "sync",
        parents=[common],
        help="Regenerate managed bot files (AGENTS.md, CLAUDE.md, t3.json, settings, registry)",
    )
    p_sync.add_argument("--dry-run", action="store_true")
    p_sync.add_argument("--json", action="store_true")

    p_upg = sub.add_parser(
        "upgrade", parents=[common], help="Upgrade workspace launcher, shared FRAMEWORK.md/README.md, and managed files"
    )
    p_upg.add_argument("--engine-path", default="")
    p_upg.add_argument("--dry-run", action="store_true")
    p_upg.add_argument("--json", action="store_true")

    # add-bot / wire-bot / remove-bot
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

    p_rem = sub.add_parser(
        "remove-bot", parents=[common], help="Archive a worker bot folder and remove it from active config/registry"
    )
    p_rem.add_argument("--slug", required=True)
    p_rem.add_argument("--json", action="store_true")

    # secret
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

    # bus
    p_bus = sub.add_parser("bus", parents=[common], help="SQLite message bus commands")
    bus_sub = p_bus.add_subparsers(dest="bus_cmd", required=True)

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

    # bus decision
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

    # decision-hook (fail-open Claude Code UserPromptSubmit hook)
    p_dh = sub.add_parser(
        "decision-hook", parents=[common], help="Fail-open UserPromptSubmit hook printing open decisions"
    )
    p_dh.add_argument("--bot", required=True)

    # botd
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

    # dispatch / digest-gate / health-gate
    p_disp = sub.add_parser("dispatch", parents=[common], help="Run one admission-gated wake dispatch pass")
    p_disp.add_argument("--dry-run", action="store_true")
    p_disp.add_argument("--bot", default=None)
    p_disp.add_argument("--json", action="store_true")

    p_dg = sub.add_parser("digest-gate", parents=[common], help="Zero-token digest preflight gate")
    p_dg.add_argument("--slot", required=True)
    p_dg.add_argument("--title", default=None)
    p_dg.add_argument("--dry-run", action="store_true")
    p_dg.add_argument("--json", action="store_true")

    p_hg = sub.add_parser("health-gate", parents=[common], help="Zero-token daily health gate")
    p_hg.add_argument("--dry-run", action="store_true")
    p_hg.add_argument("--json", action="store_true")

    # dashboard / tracker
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

    p_tr = sub.add_parser("tracker", parents=[common], help="Render a markdown-table tracker into interactive HTML")
    p_tr.add_argument("--input", required=True)
    p_tr.add_argument("--output", required=True)
    p_tr.add_argument("--title", default=None)

    # log (per-bot L2 immutable event log + FTS5/SQL search)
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

    # scheduler
    p_sch = sub.add_parser(
        "scheduler", parents=[common], help="Install, inspect, enable, disable, or remove OS background jobs"
    )
    p_sch.add_argument("action", choices=("install", "enable", "disable", "remove", "status", "plan"))
    p_sch.add_argument("--dry-run", action="store_true")
    p_sch.add_argument("--backend", choices=("auto", "windows", "macos", "systemd", "cron"), default="auto")
    p_sch.add_argument("--json", action="store_true")

    return ap


def main(argv: list[str] | None = None) -> int:
    ensure_utf8_stdio()
    ap = build_parser()
    a = ap.parse_args(argv)
    if a.cmd == "decision-hook":
        # Strictly fail-open: Claude Code blocks the user's message on exit code 2.
        try:
            root_h = find_workspace_root(a.root or None)
            txt = decisions.run_hook(root_h, a.bot)
            if txt:
                print(txt)
        except BaseException:  # noqa: BLE001
            pass
        return 0
    root = find_workspace_root(a.root or None)
    t3_db = Path(a.t3_db).expanduser() if a.t3_db else None

    try:
        if a.cmd == "version":
            info = {"t3po": __version__, "t3Runtime": platform_ops.detect_t3_version()}
            if a.json:
                _print_json(info)
            else:
                print(f"t3po {info['t3po']} (T3 runtime: {info['t3Runtime']})")
            return 0

        if a.cmd == "preflight":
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

        if a.cmd == "doctor":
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

        if a.cmd == "init":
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

        if a.cmd == "sync":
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

        if a.cmd == "upgrade":
            res = scaffold.upgrade_workspace(root, engine_path=a.engine_path or None, dry_run=a.dry_run)
            if a.json:
                _print_json(res)
            else:
                print(f"Upgraded {res['root']} ({res['fromVersion']} -> {res['toVersion']})")
            return 0

        if a.cmd == "add-bot":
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

        if a.cmd == "wire-bot":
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

        if a.cmd == "remove-bot":
            res = scaffold.remove_bot(root, slug=a.slug)
            if a.json:
                _print_json(res)
            else:
                print(f"Removed bot '{res['slug']}' (archived to {res['archivedTo'] or 'n/a'})")
            return 0

        if a.cmd == "secret":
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
                res = {
                    slug: (platform_ops.load_webhook_url(slug, sdir) is not None)
                    for slug in sorted(cfg.get("bots") or {})
                }
                if a.json:
                    _print_json({"secretsDir": str(sdir), "present": res})
                else:
                    for slug, ok in res.items():
                        print(f"  {slug:18} {'OK' if ok else 'MISSING'}")
                return 0 if all(res.values()) else 1

        if a.cmd == "bus":
            if a.bus_cmd == "send":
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

            if a.bus_cmd == "inbox":
                items = bus.inbox_messages(a.bot, root=root, include_passive=not a.no_passive)
                if a.count:
                    print(len(items))
                elif a.json:
                    _print_json(items)
                else:
                    print(bus.format_inbox_text(a.bot, items), end="")
                return 0

            if a.bus_cmd == "ack":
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

            if a.bus_cmd == "dead":
                rows = bus.list_dead_messages(root=root)
                if a.json:
                    _print_json(rows)
                else:
                    if not rows:
                        print("No dead messages.")
                    for row in rows:
                        print(f"{row['id']} -> {row['to_bot']} ({row.get('ack_reason') or 'dead'})")
                return 0

            if a.bus_cmd == "dismiss-dead":
                res = bus.dismiss_dead_message(msg_id=a.id, reason=a.reason, root=root)
                if a.json:
                    _print_json(res)
                else:
                    print(f"dismissed {res['id']} (remaining router dead: {res['remaining_router_dead']})")
                return 0

            if a.bus_cmd == "record-settled":
                res = bus.record_settled(a.bots, root=root)
                if a.json:
                    _print_json(res)
                else:
                    print(f"recorded settled: {res['id']}")
                return 0

            if a.bus_cmd == "digest-commit":
                digest_items = _parse_items(a.items) if a.items else None
                ids = [x.strip() for x in a.ids.split(",") if x.strip()] if a.ids else None
                res = bus.commit_digest(slot=a.slot, items=digest_items, ids=ids, all_before=a.all_before, root=root)
                if a.json:
                    _print_json(res)
                else:
                    print(f"committed {res['count']} digest item(s) for slot {res['slot']}")
                return 0

            if a.bus_cmd == "archive":
                res = bus.archive_bus(days=a.days, wake_log_days=a.wake_log_days, apply=a.apply, root=root)
                if a.json:
                    _print_json(res)
                else:
                    print(
                        f"{'APPLIED' if res['applied'] else 'DRY-RUN'}: {res['eligible_messages']} messages, {res['eligible_wake_log']} wake_log rows"
                    )
                return 0

            if a.bus_cmd == "stats":
                res = bus.bus_stats(root=root)
                if a.json:
                    _print_json(res)
                else:
                    print(
                        f"Bus exists={res['exists']} | status={res['by_status']} | unsent_digest={res['unsent_digest']} | dead={res['dead']}"
                    )
                return 0

            if a.bus_cmd == "decision":
                cfg = load_config(root)
                if a.dec_cmd == "add":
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
                if a.dec_cmd == "answer":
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
                if a.dec_cmd == "outcome":
                    d = decisions.set_outcome(root, decision_id=a.id, outcome=a.outcome)
                    if a.json:
                        _print_json(d)
                    else:
                        print(f"outcome saved: {d['did']}")
                    return 0
                if a.dec_cmd == "withdraw":
                    d = decisions.withdraw_decision(root, decision_id=a.id, reason=a.reason)
                    if a.json:
                        _print_json(d)
                    else:
                        print(("already withdrawn: " if d["alreadyWithdrawn"] else "withdrawn: ") + d["did"])
                    return 0
                if a.dec_cmd == "view":
                    print(decisions.write_view(root))
                    return 0
                bot_slug = a.bot.strip().lower() or (bus.detect_cwd_bot(None, root, cfg=cfg) or "")
                if a.dec_cmd == "brief":
                    if not bot_slug:
                        raise bus.BusError("--bot <slug> is required when running outside a bot folder")
                    print(
                        decisions.brief_text(root, bot_slug)
                        or f"No open or recently answered questions for {bot_slug}."
                    )
                    return 0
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

        if a.cmd == "botd":
            if a.botd_cmd == "status":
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
                    print(
                        f"tasks-drift: {data['tasksDrift']['driftCount']} | size-warnings: {len(data['sizeWarnings'])}"
                    )
                return 0 if data["dbConnected"] else botd.DB_EXIT

            if a.botd_cmd == "check-inboxes":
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
                    print(
                        f"stale={len(res['staleInboxes'])} failedTasks={len(res['failedTasks'])} drift={res['tasksDrift']}"
                    )
                return 0 if data["dbConnected"] else botd.DB_EXIT

            if a.botd_cmd == "settle-candidates":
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
                        print(
                            f"{c['name']} ({c['folder']}): idle {c['idleMinutes']}m — {c['reason']} (clipped={c['clipped']})"
                        )
                return 0

            if a.botd_cmd == "tasks-drift":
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

            if a.botd_cmd == "snapshot":
                cfg = load_config(root)
                rslug = cfg_router_slug(cfg)
                cwd_bot = memlog.detect_cwd_bot(root, cfg)
                if cwd_bot is not None and cwd_bot != rslug and cwd_bot != a.bot.strip().lower():
                    raise memlog.MemlogError(f"worker folder {cwd_bot!r} cannot snapshot bot {a.bot!r}")
                res = botd.write_snapshot(
                    root, a.bot, hook_output=a.hook_output, sync_memlog=not a.no_sync, t3_db=t3_db
                )
                if a.hook_output:
                    _print_json(res["hookJson"])
                elif a.json:
                    _print_json(res)
                else:
                    print(res["path"])
                return 0

            if a.botd_cmd == "snapshot-all":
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

        if a.cmd == "log":
            cfg = load_config(root)
            rslug = cfg_router_slug(cfg)
            if a.log_cmd == "sync":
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
                        print(
                            f"{res['bot']}: events={res['totals']['events']}, runs={res['totals']['runs']} (+{w} updated)"
                        )
                return 0

            slug = memlog.resolve_and_verify_bot(root, a.bot or None)
            if a.log_cmd == "describe":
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

            if a.log_cmd == "search":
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

            if a.log_cmd == "read":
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

            if a.log_cmd == "query":
                res = memlog.query_events(root, slug, a.sql, limit=a.limit)
                if a.json:
                    _print_json(res)
                else:
                    blocks = [json.dumps(row, ensure_ascii=False, default=str) for row in res["rows"]]
                    suffix = " (truncated)" if res["truncated"] else ""
                    print(memlog.format_fenced_text(f"SQL `{slug}`: {res['count']} row(s){suffix}", blocks))
                return 0

        if a.cmd == "dispatch":
            res = dispatch.dispatch_once(dry_run=a.dry_run, only_bot=a.bot, root=root, t3_db=t3_db)
            if a.json:
                _print_json(res)
            else:
                print(f"dispatch: status={res['status']} sent={len(res['sent'])} deferred={len(res['deferred'])}")
            return 0

        if a.cmd == "digest-gate":
            res = dispatch.digest_gate(a.slot, title=a.title, dry_run=a.dry_run, root=root, t3_db=t3_db)
            if a.json:
                _print_json(res)
            else:
                print(f"digest-gate ({a.slot}): {res['action']} — {res.get('detail', '')}")
            return 0

        if a.cmd == "health-gate":
            res = dispatch.health_gate(dry_run=a.dry_run, root=root, t3_db=t3_db)
            if a.json:
                _print_json(res)
            else:
                print(f"health-gate: {res['action']} (reasons={len(res.get('reasons', []))})")
            return 0

        if a.cmd == "dashboard":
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

        if a.cmd == "tracker":
            out = tracker.render_tracker_file(a.input, a.output, title=a.title)
            print(out)
            return 0

        if a.cmd == "scheduler":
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

        return 0
    except (bus.BusError, memlog.MemlogError) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return e.exit_code
    except (ValueError, FileExistsError, RuntimeError, OSError, subprocess.CalledProcessError, sqlite3.Error) as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
