"""Workspace initialization and worker bot lifecycle (`init`, `add-bot`, `wire-bot`, `remove-bot`)."""

from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

from .. import __version__, botd, bus, platform_ops
from ..config import (
    config_path,
    default_config,
    default_engine_path,
    load_config,
    now_local,
    router_state_dir,
    save_config,
    secrets_dir_for,
    timezone_warning,
)
from ..config import router_slug as cfg_router_slug
from ..core import BOT_SLUG_RE, NON_BOT_DIRS, RECIPE_RE, fmt_utc, read_text, write_atomic
from .blueprints import (
    MAIL_MCP_PRESETS,
    _draft_rule_line,
    _render_custom_files,
    _render_desk_md,
    _render_digest_task_md,
    _render_emails_files,
    _render_router_context_md,
    _render_router_instructions_md,
    _render_router_rare_md,
    _render_router_refresh_md,
    _render_rt1_task_md,
    _render_wwake_task_md,
    _shadow_mode_line,
    build_mail_deny_rules,
)
from .ops import _require_initialized, _workspace_lock, sync_workspace
from .templates import (
    render_framework_md,
    render_new_router_thread_md,
    render_policy_md,
    render_workspace_readme_md,
)


def init_workspace(
    root: Path | str,
    *,
    owner_name: str = "Owner",
    router_name: str = "t3po",
    router_slug: str = "router",
    timezone: str = "local",
    scheduler_mode: str = "os",
    engine_path: Path | str | None = None,
    secrets_dir: Path | str | None = None,
    t3_db_path: str = "",
    t3_env_id: str = "",
    shadow_mode_default: bool = True,
    auto_settle: bool = True,
    quiet_hours_enabled: bool = True,
    quiet_from: str = "22:00",
    quiet_until: str = "07:00",
    digest_slots: list[dict[str, str]] | None = None,
    health_time: str = "07:30",
    concurrency_cap: int = 2,
    force: bool = False,
) -> dict[str, Any]:
    r = Path(root).expanduser().resolve()
    if config_path(r).is_file() and not force:
        raise FileExistsError(f"Workspace already initialized at {r} (pass --force to re-initialize config)")

    cfg = default_config(
        owner_name=owner_name,
        router_name=router_name,
        router_slug=router_slug,
        timezone=timezone,
        scheduler_mode=scheduler_mode,
        engine_path=engine_path or default_engine_path(),
        secrets_dir=secrets_dir,
        t3_db_path=t3_db_path,
        t3_env_id=t3_env_id,
        shadow_mode_default=shadow_mode_default,
        auto_settle=auto_settle,
        quiet_hours_enabled=quiet_hours_enabled,
        quiet_from=quiet_from,
        quiet_until=quiet_until,
        digest_slots=digest_slots,
        health_time=health_time,
        concurrency_cap=concurrency_cap,
    )

    # Record router's task IDs in config
    dg_ids = [s["id"] for s in (cfg["scheduler"]["digest_slots"] or []) if isinstance(s, dict) and s.get("id")]
    cfg["bots"][router_slug]["tasks"] = ["W-WAKE", "RT-1", *dg_ids]

    r.mkdir(parents=True, exist_ok=True)
    for d in (
        r / "bin",
        r / "shared" / "log",
        r / "_archive",
        r / router_slug / "state" / "desk",
        r / router_slug / "tasks",
    ):
        d.mkdir(parents=True, exist_ok=True)

    save_config(r, cfg)
    today = now_local(cfg).date().isoformat()

    # Shared docs
    write_atomic(r / "POLICY.md", render_policy_md(cfg))
    write_atomic(r / "shared" / "FRAMEWORK.md", render_framework_md(r, cfg))
    write_atomic(r / "README.md", render_workspace_readme_md(r, cfg))
    write_atomic(r / "NEW-ROUTER-THREAD.md", render_new_router_thread_md(r, cfg))
    write_atomic(
        r / "shared" / "decisions-log.md",
        "# Decisions Log\n\n_Resolved decisions moved here by the router with timestamp and exact owner answer._\n\n| Decision | Answer | When |\n|---|---|---|\n",
    )
    write_atomic(
        r / "shared" / "facts.md",
        f"# Workspace Facts\n\n_Shared stable facts about {owner_name}'s tools and accounts. Never store secret values here._\n\n- Owner: {owner_name}\n- Timezone: `{timezone}`\n",
    )

    # Router files
    rdir = r / router_slug
    write_atomic(rdir / "CONTEXT.md", _render_router_context_md(r, cfg))
    write_atomic(rdir / "instructions.md", _render_router_instructions_md(r, cfg))
    write_atomic(rdir / "refresh.md", _render_router_refresh_md(r, cfg))
    write_atomic(rdir / "rare.md", _render_router_rare_md(r, cfg))
    write_atomic(
        rdir / "memory.md", f"# {router_name} memory\n\n- ({today}) Workspace initialized with t3po v{__version__}.\n"
    )
    write_atomic(
        rdir / "state" / "journal.md",
        f"# Journal ({router_slug})\n\n- ({today}) Initialized. Waiting for T3 project & thread wiring.\n",
    )
    write_atomic(rdir / "state" / "last-run.md", f"# Last run ({router_slug})\n\n- ({today}) Workspace initialized.\n")
    write_atomic(
        rdir / "state" / "rotation.md",
        f"# Thread rotation\n\n- T3 version at init: `{platform_ops.detect_t3_version()}` ({today})\n",
    )

    write_atomic(rdir / "tasks" / "W-WAKE.md", _render_wwake_task_md(r, cfg, router_slug, router_name, is_router=True))
    write_atomic(rdir / "tasks" / "RT-1.md", _render_rt1_task_md(r, cfg))
    for slot_item in cfg["scheduler"]["digest_slots"]:
        write_atomic(rdir / "tasks" / f"{slot_item['id']}.md", _render_digest_task_md(r, cfg, slot_item))

    # Initialize empty bus.sqlite and generated pending-decisions view
    c = bus.connect(bus.db_path(r))
    if c is not None:
        c.close()
    from .. import decisions as _decisions

    _decisions.write_view(r)

    sync_res = sync_workspace(r, dry_run=False)
    tz_warn = timezone_warning(timezone)
    warnings = [tz_warn] if tz_warn else []
    return {
        "root": str(r),
        "router": router_slug,
        "secretsDir": str(secrets_dir_for(cfg)),
        "warnings": warnings,
        "sync": sync_res,
    }


def add_bot(
    root: Path | str,
    *,
    slug: str,
    name: str,
    blueprint: str = "custom",
    role: str = "",
    scope: str = "",
    not_my_job: str = "",
    stay_quiet_when: str = "",
    schedule: str = "",
    shadow: bool | None = None,
    deny: list[str] | None = None,
    model: str = "",
    use_tracker: bool = False,
    # emails-specific
    email_address: str = "",
    mcp_provider: str = "claude_ai_gmail",
    custom_mcp_prefix: str = "",
    triage_rules: str = "",
    allow_drafts: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    r = Path(root).resolve()
    _require_initialized(r)
    with _workspace_lock(r):
        return _add_bot_locked(
            r,
            slug=slug,
            name=name,
            blueprint=blueprint,
            role=role,
            scope=scope,
            not_my_job=not_my_job,
            stay_quiet_when=stay_quiet_when,
            schedule=schedule,
            shadow=shadow,
            deny=deny,
            model=model,
            use_tracker=use_tracker,
            email_address=email_address,
            mcp_provider=mcp_provider,
            custom_mcp_prefix=custom_mcp_prefix,
            triage_rules=triage_rules,
            allow_drafts=allow_drafts,
            force=force,
        )


def _add_bot_locked(
    r: Path,
    *,
    slug: str,
    name: str,
    blueprint: str,
    role: str,
    scope: str,
    not_my_job: str,
    stay_quiet_when: str,
    schedule: str,
    shadow: bool | None,
    deny: list[str] | None,
    model: str,
    use_tracker: bool,
    email_address: str,
    mcp_provider: str,
    custom_mcp_prefix: str,
    triage_rules: str,
    allow_drafts: bool,
    force: bool,
) -> dict[str, Any]:
    cfg = load_config(r)
    rslug = cfg_router_slug(cfg)
    s = slug.strip().lower()
    if not BOT_SLUG_RE.match(s) or s in NON_BOT_DIRS or s == rslug:
        raise ValueError(f"invalid worker bot slug: {slug!r}")
    if s in (cfg.get("bots") or {}) and not force:
        raise ValueError(f"bot '{s}' already exists (pass --force to overwrite)")

    bp = (blueprint or "custom").strip().lower()
    if bp not in ("emails", "custom"):
        raise ValueError(f"unsupported blueprint {blueprint!r}; choose 'emails' or 'custom'")

    today = now_local(cfg).date().isoformat()
    use_shadow = bool((cfg.get("policy") or {}).get("shadow_mode_default", True) if shadow is None else shadow)
    merged_deny = list(deny or [])
    status = "active"
    tasks_list = ["W-WAKE"]
    sched_str = schedule.strip()
    if sched_str.lower() in ("none", "on-demand", "ondemand", "manual"):
        sched_str = ""
    extra: dict[str, Any] = {}
    mcp_meta: dict[str, Any] = {}

    if bp == "emails":
        if not role:
            role = f"Email triage for {email_address or 'primary inbox'}: label, archive, and star. NEVER send, reply, forward, trash, or mark spam."
        if not sched_str and schedule.strip().lower() not in ("none", "on-demand", "ondemand", "manual"):
            sched_str = "fixed_time 08:15 Mon-Fri"
        if sched_str and botd.parse_schedule_spec(sched_str) is None:
            raise ValueError(
                f"invalid schedule {sched_str!r}; expected e.g. 'fixed_time 08:15 Mon-Fri', 'interval 4h', or 'none'"
            )
        if mcp_provider == "none":
            status = "paused"
        mail_deny = build_mail_deny_rules(mcp_provider, custom_mcp_prefix, allow_drafts=allow_drafts)
        merged_deny = list(dict.fromkeys([*mail_deny, *merged_deny]))
        if sched_str:
            tasks_list.append("EM-1")
        mcp_meta = {
            "provider": mcp_provider,
            "custom_prefix": custom_mcp_prefix,
            "email_address": email_address,
            "allow_drafts": allow_drafts,
        }
        bp_files = _render_emails_files(
            r,
            cfg,
            slug=s,
            name=name,
            email_address=email_address,
            mcp_provider=mcp_provider,
            custom_prefix=custom_mcp_prefix,
            triage_rules=triage_rules,
            allow_drafts=allow_drafts,
            schedule=sched_str,
            shadow=use_shadow,
            status=status,
        )
    else:
        if not role:
            role = f"{name} specialist worker"
        if sched_str and botd.parse_schedule_spec(sched_str) is None:
            raise ValueError(
                f"invalid schedule {sched_str!r}; expected e.g. 'fixed_time 09:00 Mon-Fri', 'interval 4h', or 'none'"
            )
        if sched_str:
            tasks_list.append("JOB-1")
        if use_tracker:
            extra["use_tracker"] = True
        bp_files = _render_custom_files(
            r,
            cfg,
            slug=s,
            name=name,
            role=role,
            scope=scope,
            not_my_job=not_my_job,
            stay_quiet_when=stay_quiet_when,
            schedule=sched_str,
            shadow=use_shadow,
            use_tracker=use_tracker,
        )

    spec = {
        "slug": s,
        "name": name,
        "project_title": f"Bot: {name}",
        "role": role,
        "blueprint": bp,
        "thread_id": "",
        "project_id": "",
        "model": model,
        "status": status,
        "shadow": use_shadow,
        "fresh_session": True,
        "deny": merged_deny,
        "tasks": tasks_list,
        "mcp": mcp_meta,
        "extra": extra,
    }
    cfg.setdefault("bots", {})[s] = spec
    save_config(r, cfg)

    bot_dir = r / s
    (bot_dir / "state").mkdir(parents=True, exist_ok=True)
    (bot_dir / "tasks").mkdir(parents=True, exist_ok=True)

    for rel, content in bp_files.items():
        write_atomic(bot_dir / rel, content)
    write_atomic(bot_dir / "tasks" / "W-WAKE.md", _render_wwake_task_md(r, cfg, s, name, is_router=False))
    write_atomic(
        bot_dir / "memory.md",
        f"# {name} memory\n\n- ({today}) Bot created ({bp} blueprint; shadow={'on' if use_shadow else 'off'}).\n",
    )
    write_atomic(
        bot_dir / "state" / "journal.md",
        f"# Journal ({s})\n\n- ({today}) Created. Waiting for T3 project & thread launch.\n",
    )
    write_atomic(bot_dir / "state" / "last-run.md", f"# Last run ({s})\n\n- ({today}) Not run yet.\n")

    desk_file = router_state_dir(r, cfg) / "desk" / f"{s}.md"
    if not desk_file.is_file() or force:
        write_atomic(desk_file, _render_desk_md(s, name, today, sched_str or "on-demand (W-WAKE)"))

    sync_res = sync_workspace(r, dry_run=False)
    return {
        "slug": s,
        "name": name,
        "blueprint": bp,
        "status": status,
        "shadow": use_shadow,
        "path": str(bot_dir),
        "sync": sync_res,
    }


def _update_bot_mode_doc(bot_dir: Path, *, blueprint: str, slug: str, owner: str, shadow: bool) -> None:
    mode_line = _shadow_mode_line(blueprint, slug, owner, shadow)
    ins_p = bot_dir / "instructions.md"
    if ins_p.is_file():
        txt = read_text(ins_p)
        new_txt = re.sub(r"(?m)^(-\s+\*\*Mode:\*\*\s*).*$", lambda m: f"{m.group(1)}{mode_line}", txt)
        if new_txt != txt:
            write_atomic(ins_p, new_txt)


def _update_emails_activation_docs(
    bot_dir: Path,
    *,
    mcp_provider: str,
    custom_prefix: str,
    status: str | None,
    allow_drafts: bool | None = None,
    owner: str = "Owner",
) -> None:
    preset = MAIL_MCP_PRESETS.get(mcp_provider, {})
    mcp_label = preset.get("label") or (
        f"Custom mail MCP ({custom_prefix})" if mcp_provider == "custom" else "None connected yet (paused)"
    )
    read_hint = preset.get("read_hint") or "Use your configured read/search/label mail MCP tools."
    ctx_p = bot_dir / "CONTEXT.md"
    if ctx_p.is_file():
        txt = read_text(ctx_p)
        new_txt = txt
        if status == "active":
            new_txt = re.sub(r"\n?>\s*\*\*Status: PAUSED\*\*[^\n]*\n?", "\n", new_txt)
        new_txt = re.sub(
            r"(?m)^(1\.\s+Read new and unread mail since the last run via )[^\n]+\.$",
            lambda m: f"{m.group(1)}`{mcp_label}`.",
            new_txt,
        )
        if new_txt != txt:
            write_atomic(ctx_p, new_txt)
    ins_p = bot_dir / "instructions.md"
    if ins_p.is_file():
        txt = read_text(ins_p)
        new_txt = re.sub(r"(?m)^(-\s+\*\*Mail MCP:\*\*\s*).*$", lambda m: f"{m.group(1)}{mcp_label}", txt)
        new_txt = re.sub(r"(?m)^(-\s+Tool hint:\s*).*$", lambda m: f"{m.group(1)}`{read_hint}`", new_txt)
        if allow_drafts is not None:
            dr = _draft_rule_line(owner, allow_drafts)
            new_txt = re.sub(r"(?m)^(-\s+\*\*Drafts:\*\*\s*).*$", lambda m: f"{m.group(1)}{dr}", new_txt)
        if new_txt != txt:
            write_atomic(ins_p, new_txt)


def wire_bot(
    root: Path | str,
    *,
    slug: str,
    project_id: str | None = None,
    thread_id: str | None = None,
    model: str | None = None,
    status: str | None = None,
    shadow: bool | None = None,
    mcp_provider: str | None = None,
    custom_mcp_prefix: str | None = None,
    allow_drafts: bool | None = None,
    task_updates: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Update a bot's live T3 IDs (`project_id`, `thread_id`, `scheduledTaskId`, `shadow`, `status`, mail MCP deny rules)."""
    r = Path(root).resolve()
    _require_initialized(r)
    with _workspace_lock(r):
        cfg = load_config(r)
        rslug = cfg_router_slug(cfg)
        s = slug.strip().lower()
        if s not in (cfg.get("bots") or {}):
            raise ValueError(f"unknown bot '{s}'")
        entry = cfg["bots"][s]
        if project_id is not None:
            entry["project_id"] = project_id
            if s == rslug:
                cfg["router"]["project_id"] = project_id
        if thread_id is not None:
            old_tid = str(entry.get("thread_id") or "").strip()
            if old_tid and old_tid != thread_id:
                prev_tids = list(entry.get("previous_thread_ids") or [])
                if old_tid not in prev_tids:
                    prev_tids.append(old_tid)
                entry["previous_thread_ids"] = prev_tids
            entry["thread_id"] = thread_id
            if s == rslug:
                cfg["router"]["thread_id"] = thread_id
        if model is not None:
            entry["model"] = model
            if s == rslug:
                cfg["router"]["model"] = model
        if status is not None:
            entry["status"] = status
        owner_name = str((cfg.get("owner") or {}).get("name") or "Owner")
        if shadow is not None:
            entry["shadow"] = bool(shadow)
            if s != rslug:
                _update_bot_mode_doc(
                    r / s,
                    blueprint=str(entry.get("blueprint") or "custom"),
                    slug=s,
                    owner=owner_name,
                    shadow=bool(shadow),
                )

        if entry.get("blueprint") == "emails" and (
            mcp_provider is not None or custom_mcp_prefix is not None or allow_drafts is not None
        ):
            mcp_meta = dict(entry.get("mcp") or {})
            prov = mcp_provider if mcp_provider is not None else str(mcp_meta.get("provider") or "none")
            pref = custom_mcp_prefix if custom_mcp_prefix is not None else str(mcp_meta.get("custom_prefix") or "")
            drafts = allow_drafts if allow_drafts is not None else bool(mcp_meta.get("allow_drafts", False))
            old_prov = str(mcp_meta.get("provider") or "none")
            old_pref = str(mcp_meta.get("custom_prefix") or "")
            old_deny = (
                set(build_mail_deny_rules(old_prov, old_pref, allow_drafts=bool(mcp_meta.get("allow_drafts", False))))
                if (old_prov != "custom" or old_pref.strip())
                else set()
            )
            keep_custom = [d for d in (entry.get("deny") or []) if d not in old_deny]
            new_mail_deny = build_mail_deny_rules(prov, pref, allow_drafts=drafts)
            entry["deny"] = list(dict.fromkeys([*new_mail_deny, *keep_custom]))
            mcp_meta.update({"provider": prov, "custom_prefix": pref, "allow_drafts": drafts})
            entry["mcp"] = mcp_meta
            _update_emails_activation_docs(
                r / s,
                mcp_provider=prov,
                custom_prefix=pref,
                status=status or entry.get("status"),
                allow_drafts=drafts,
                owner=owner_name,
            )
        elif entry.get("blueprint") == "emails" and status == "active":
            mcp_meta = dict(entry.get("mcp") or {})
            _update_emails_activation_docs(
                r / s,
                mcp_provider=str(mcp_meta.get("provider") or "none"),
                custom_prefix=str(mcp_meta.get("custom_prefix") or ""),
                status="active",
                allow_drafts=bool(mcp_meta.get("allow_drafts", False)),
                owner=owner_name,
            )

        save_config(r, cfg)

        # Sync EM-1 task header status when activating/pausing an emails bot
        if entry.get("blueprint") == "emails" and status in ("active", "paused"):
            em1 = r / s / "tasks" / "EM-1.md"
            if em1.is_file():
                txt = read_text(em1)
                new_txt = re.sub(r"(?m)^(-\s+\*\*status:\*\*\s*).*$", rf"\1{status}", txt, count=1)
                if new_txt != txt:
                    write_atomic(em1, new_txt)

        updated_tasks: list[str] = []
        for task_code, live_id in (task_updates or {}).items():
            if not RECIPE_RE.match(task_code):
                raise ValueError(f"invalid task code {task_code!r}")
            tf = r / s / "tasks" / f"{task_code}.md"
            if not tf.is_file():
                raise ValueError(f"task file not found for bot '{s}': {tf}")
            txt = read_text(tf)
            new_txt = re.sub(
                r"(?m)^(-\s+\*\*scheduledTaskId:\*\*\s*).*$",
                rf"\1`{live_id}`",
                txt,
                count=1,
            )
            if new_txt != txt:
                write_atomic(tf, new_txt)
                updated_tasks.append(task_code)

        sync_workspace(r, dry_run=False)
        return {"slug": s, "entry": entry, "updatedTasks": updated_tasks}


def remove_bot(root: Path | str, *, slug: str) -> dict[str, Any]:
    """Archive a worker bot folder safely to `_archive/`, drain its pending bus rows, and update config/registry."""
    r = Path(root).resolve()
    _require_initialized(r)
    with _workspace_lock(r):
        cfg = load_config(r)
        rslug = cfg_router_slug(cfg)
        s = slug.strip().lower()
        if s == rslug:
            raise ValueError("refusing to remove the router bot")
        if s not in (cfg.get("bots") or {}):
            raise ValueError(f"unknown bot '{s}'")

        t = now_local(cfg)
        src = r / s
        archived_to = ""
        if src.is_dir():
            dest = r / "_archive" / f"{s}-{t:%Y%m%d-%H%M%S}"
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src), str(dest))
            archived_to = str(dest)

        desk = router_state_dir(r, cfg) / "desk" / f"{s}.md"
        if desk.is_file():
            desk_arch = r / "_archive" / f"desk-{s}-{t:%Y%m%d-%H%M%S}.md"
            desk_arch.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(desk), str(desk_arch))

        # Clean up pending bus items and reservations so dispatch/health-gate don't log perpetual `no_url` / stale alerts.
        cleared_bus = 0
        if bus.db_path(r).is_file():
            c = bus.connect(bus.db_path(r))
            assert c is not None
            try:
                c.execute("BEGIN IMMEDIATE")
                cur = c.execute(
                    """UPDATE messages
                       SET status = 'acked', acked_at = ?, ack_reason = 'bot removed',
                           claim_token = NULL, claim_expires_at = NULL
                       WHERE LOWER(to_bot) = ? AND status IN ('pending', 'woken')""",
                    (fmt_utc(t), s),
                )
                cleared_bus = int(cur.rowcount or 0)
                c.execute("DELETE FROM wake_reservations WHERE LOWER(bot) = ?", (s,))
                c.execute("COMMIT")
            except BaseException:
                try:
                    c.execute("ROLLBACK")
                except Exception:  # noqa: BLE001
                    pass
                raise
            finally:
                c.close()

        cfg["bots"].pop(s, None)
        save_config(r, cfg)
        sync_workspace(r, dry_run=False)
        return {"slug": s, "archivedTo": archived_to, "clearedBusRows": cleared_bus}
