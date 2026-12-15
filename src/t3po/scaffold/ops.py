"""Workspace sync, upgrade, locking, and diagnostics (`preflight`, `doctor`)."""

from __future__ import annotations

import contextlib
import difflib
import getpass
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from .. import __version__, botd, bus, platform_ops, scheduler
from ..config import (
    CONFIG_FILENAME,
    config_path,
    default_engine_path,
    default_workspace_root,
    detect_local_tz_info,
    is_t3po_workspace,
    load_config,
    now_local,
    resolve_t3_db_path,
    router_state_dir,
    save_config,
    secrets_dir_for,
    zoneinfo_available,
)
from ..core import render_registry, write_atomic
from .templates import (
    render_agents_md,
    render_claude_settings,
    render_framework_md,
    render_t3_json,
    render_workspace_launcher,
    render_workspace_readme_md,
)


def _require_initialized(root: Path) -> None:
    if not config_path(root).is_file():
        raise ValueError(f"workspace not initialized at {root} (missing {CONFIG_FILENAME} — run `t3po init` first)")


@contextlib.contextmanager
def _workspace_lock(root: Path, timeout: float = 10.0, stale_sec: float = 60.0) -> Iterator[None]:
    """Cross-platform lock file serializing read-modify-write updates on config.json."""
    lock_path = root / ".t3po-config.lock"
    deadline = time.monotonic() + timeout
    fd: int | None = None
    while True:
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            os.close(fd)
            fd = None
            break
        except FileExistsError:
            try:
                if time.time() - lock_path.stat().st_mtime > stale_sec:
                    lock_path.unlink(missing_ok=True)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise RuntimeError(f"timed out waiting for workspace config lock: {lock_path}") from None
            time.sleep(0.05)
    try:
        yield
    finally:
        try:
            lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _current_text(p: Path) -> str | None:
    try:
        return p.read_bytes().decode("utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        return ""


def _change_label(old: str | None, new: str) -> str:
    if old is None:
        return f"create (+{len(new.splitlines())} lines)"
    diff = list(difflib.unified_diff(old.lstrip("\ufeff").splitlines(), new.splitlines(), lineterm="", n=0))
    plus = sum(1 for d in diff if d.startswith("+") and not d.startswith("+++"))
    minus = sum(1 for d in diff if d.startswith("-") and not d.startswith("---"))
    return f"update (+{plus} -{minus} lines)" if (plus or minus) else "update (line endings)"


def sync_workspace(root: Path | str, *, dry_run: bool = False) -> dict[str, Any]:
    """Idempotently sync managed files (`bin/t3po.py`, `registry.md`, per-bot `AGENTS.md`/`CLAUDE.md`/`t3.json`/`.claude/settings.json`).

    Never touches user-authored `instructions.md`, `memory.md`, `CONTEXT.md`, `POLICY.md`, or `settings.local.json`.
    """
    r = Path(root).resolve()
    _require_initialized(r)
    cfg = load_config(r)
    today = now_local(cfg).date().isoformat()
    changes: list[str] = []
    counts = {"created": 0, "updated": 0, "unchanged": 0}

    def _apply(rel: str, content: str) -> None:
        p = r / rel
        old = _current_text(p)
        if old == content:
            counts["unchanged"] += 1
            return
        counts["created" if old is None else "updated"] += 1
        changes.append(f"{'WOULD ' if dry_run else ''}{_change_label(old, content)}: {rel}")
        if not dry_run:
            write_atomic(p, content)

    _apply("bin/t3po.py", render_workspace_launcher())
    _apply("registry.md", render_registry(cfg, today))

    for slug, spec in sorted((cfg.get("bots") or {}).items()):
        bot_dir = r / slug
        if not bot_dir.is_dir():
            if not dry_run:
                bot_dir.mkdir(parents=True, exist_ok=True)
        agents_txt = render_agents_md(r, cfg, spec)
        _apply(f"{slug}/AGENTS.md", agents_txt)
        _apply(f"{slug}/CLAUDE.md", agents_txt)
        _apply(f"{slug}/t3.json", json.dumps(render_t3_json(r, cfg, spec), indent=2) + "\n")
        _apply(f"{slug}/.claude/settings.json", json.dumps(render_claude_settings(r, cfg, spec), indent=2) + "\n")
        snap = bot_dir / "state" / "journal-auto.md"
        if not snap.is_file():
            if dry_run:
                changes.append(f"WOULD create: {slug}/state/journal-auto.md")
            else:
                botd.write_snapshot(r, slug, sync_memlog=False)
                changes.append(f"create: {slug}/state/journal-auto.md")

    return {"root": str(r), "dryRun": dry_run, "counts": counts, "changes": changes}


def upgrade_workspace(
    root: Path | str, *, engine_path: Path | str | None = None, dry_run: bool = False
) -> dict[str, Any]:
    """Refresh engine pointer, shared framework docs (backing up prior versions), and managed bot files."""
    r = Path(root).resolve()
    _require_initialized(r)
    with _workspace_lock(r):
        cfg = load_config(r)
        eng = str(Path(engine_path).resolve()) if engine_path else str(default_engine_path())
        old_ver = str(cfg.get("engine_version") or "unknown")
        t = now_local(cfg)

        cfg["engine_path"] = eng
        cfg["engine_version"] = __version__
        if not dry_run:
            backup_dir = r / "_archive" / "upgrades" / f"{t:%Y%m%d-%H%M%S}"
            for rel in ("shared/FRAMEWORK.md", "README.md"):
                p = r / rel
                if p.is_file():
                    backup_dir.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(p, backup_dir / p.name)
            save_config(r, cfg)
            write_atomic(r / "shared" / "FRAMEWORK.md", render_framework_md(r, cfg))
            write_atomic(r / "README.md", render_workspace_readme_md(r, cfg))

        sync_res = sync_workspace(r, dry_run=dry_run)
        return {
            "root": str(r),
            "fromVersion": old_ver,
            "toVersion": __version__,
            "enginePath": eng,
            "dryRun": dry_run,
            "sync": sync_res,
        }


# ---------- Diagnostics (`preflight` & `doctor`) ----------


def _detect_suggested_owner() -> str:
    """Best-effort local first-name suggestion for setup cards (never fails, never written to repo)."""
    try:
        r = subprocess.run(
            ["git", "config", "--get", "user.name"],
            capture_output=True,
            text=True,
            timeout=2,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if r.returncode == 0 and r.stdout.strip():
            first = r.stdout.strip().split()[0]
            if first and first.replace("-", "").replace("'", "").isalpha():
                return first
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        u = getpass.getuser().strip()
        if u and u.replace("_", "").replace("-", "").isalnum():
            return u.split(".")[0].capitalize()
    except Exception:  # noqa: BLE001
        pass
    return ""


def run_preflight(root: Path | str | None = None, *, t3_db: Path | None = None) -> dict[str, Any]:
    """Environment preflight check run by the setup agent before the questionnaire."""
    checked = Path(root).expanduser().resolve() if root else default_workspace_root()
    ws_exists = is_t3po_workspace(checked)
    cfg = load_config(checked) if ws_exists else None
    db_path = t3_db if t3_db is not None else resolve_t3_db_path(cfg)
    plat = platform_ops.platform_summary()
    tz_info = detect_local_tz_info()
    return {
        "engineVersion": __version__,
        "enginePath": str(default_engine_path()),
        "pythonOk": sys.version_info >= (3, 10),
        "platform": plat,
        "localTimezone": tz_info,
        "zoneinfoAvailable": zoneinfo_available(),
        "suggestedOwner": _detect_suggested_owner(),
        "defaultWorkspace": str(default_workspace_root()),
        "checkedWorkspace": str(checked),
        "t3DbPath": str(db_path),
        "t3DbFound": db_path.is_file(),
        "defaultSecretsDir": str(secrets_dir_for(cfg)),
        "workspaceExists": ws_exists,
    }


def run_doctor(root: Path | str, *, t3_db: Path | None = None) -> dict[str, Any]:
    """Health check across workspace config, secrets, bus, T3 DB, drift, and scheduler."""
    r = Path(root).resolve()
    issues: list[str] = []
    if not config_path(r).is_file():
        return {"ok": False, "root": str(r), "issues": ["config.json not found — run `t3po init` first"]}

    cfg = load_config(r)
    sec_dir = secrets_dir_for(cfg)
    status = botd.collect_status(r, db_path=t3_db)
    stats = bus.bus_stats(root=r)

    if not status.get("dbConnected"):
        issues.append(f"T3 database unavailable: {status.get('dbError')}")
    if status.get("busError"):
        issues.append(str(status["busError"]))
    if (status.get("tasksDrift") or {}).get("driftCount"):
        issues.append(f"tasks-drift: {status['tasksDrift']['driftCount']} issue(s)")
    if status.get("failedTasks"):
        issues.append(f"{len(status['failedTasks'])} failed T3 task(s)")
    if stats.get("dead"):
        issues.append(f"{stats['dead']} dead bus message(s)")

    missing_secrets: list[str] = []
    unwired_threads: list[str] = []
    for slug, spec in (cfg.get("bots") or {}).items():
        if not spec.get("thread_id"):
            unwired_threads.append(slug)
        if platform_ops.load_webhook_url(slug, sec_dir) is None:
            missing_secrets.append(slug)

    if unwired_threads:
        issues.append(f"bots without wired thread_id: {', '.join(sorted(unwired_threads))}")
    if missing_secrets:
        issues.append(f"missing W-WAKE webhook URL secret file(s) for: {', '.join(sorted(missing_secrets))}")

    sched_mode = (cfg.get("scheduler") or {}).get("mode", "os")
    sched_installed = (router_state_dir(r, cfg) / "scheduler-installed.json").is_file()
    sched_info = (
        scheduler.manage_scheduler(r, "status")
        if (sched_mode == "os" and sched_installed)
        else scheduler.manage_scheduler(r, "plan", dry_run=True)
    )
    for fp in status.get("failedProbes") or []:
        issues.append(f"probe/scheduler {fp.get('probeId')}: {fp.get('detail') or fp.get('status')}")

    return {
        "ok": len(issues) == 0,
        "root": str(r),
        "engineVersion": __version__,
        "schedulerMode": sched_mode,
        "schedulerInstalled": sched_installed,
        "schedulerBackend": sched_info.get("backend"),
        "t3Connected": bool(status.get("dbConnected")),
        "t3Version": platform_ops.detect_t3_version(),
        "botCount": len(cfg.get("bots") or {}),
        "busStats": stats,
        "sizeWarnings": status.get("sizeWarnings") or [],
        "issues": issues,
    }
