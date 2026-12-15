"""Cross-platform OS scheduler installer & inspector for t3po.

Supports:
  - Windows: Task Scheduler via PowerShell (`Register-ScheduledTask`, Interactive, Limited, IgnoreNew, pythonw.exe)
  - macOS: `launchd` user LaunchAgents (`~/Library/LaunchAgents/io.t3po.<ws>.<job>.plist`)
  - Linux: `systemd --user` timers (`~/.config/systemd/user/t3po-<ws>-<job>.{service,timer}`) with `cron` fallback
  - `t3-only` mode: skips OS jobs cleanly and returns the equivalent T3 scheduled task definitions.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import xml.sax.saxutils as xmlutil
from pathlib import Path
from typing import Any

from .config import load_config, now_local, router_state_dir
from .config import router_slug as cfg_router_slug
from .core import fmt_iso, fmt_utc, read_text, write_atomic


def workspace_tag(root: Path | str) -> str:
    """Short deterministic filesystem-safe identifier for this workspace (supports multiple workspaces)."""
    resolved = str(Path(root).resolve())
    h = hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:6]
    stem = re.sub(r"[^a-z0-9]+", "", Path(root).name.lower())[:12] or "ws"
    return f"{stem}-{h}"


def planned_jobs(root: Path | str, cfg: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Compute the canonical list of background scheduler jobs for this workspace."""
    r = Path(root).resolve()
    c = cfg if cfg is not None else load_config(r)
    sched = c.get("scheduler") or {}
    launcher = r / "bin" / "t3po.py"
    interval_min = int(sched.get("dispatch_interval_min", 2))
    health_time = str(sched.get("health_time") or "07:30")
    digest_slots = sched.get("digest_slots") or []
    dash_times = sched.get("dashboard_times") or []

    jobs: list[dict[str, Any]] = [
        {
            "id": "dispatch",
            "name": "Dispatch",
            "kind": "interval",
            "minutes": interval_min,
            "args": ["-I", str(launcher), "dispatch"],
            "description": f"t3po admission-gated wake dispatcher (every {interval_min} min)",
        },
        {
            "id": "health",
            "name": f"Health-{health_time.replace(':', '')}",
            "kind": "daily",
            "at": health_time,
            "args": ["-I", str(launcher), "health-gate"],
            "description": f"t3po daily zero-token health gate ({health_time})",
        },
    ]

    for slot in digest_slots:
        if not isinstance(slot, dict) or not slot.get("time"):
            continue
        tm = str(slot["time"])
        ttl = str(slot.get("title") or f"Digest {tm}")
        tag = tm.replace(":", "")
        jobs.append(
            {
                "id": f"digest-{tag}",
                "name": f"Digest-{tag}",
                "kind": "daily",
                "at": tm,
                "args": ["-I", str(launcher), "digest-gate", "--slot", tm, "--title", ttl],
                "description": f"t3po digest preflight gate ({tm})",
            }
        )

    for tm in dash_times:
        s = str(tm).strip()
        if not s:
            continue
        tag = s.replace(":", "")
        jobs.append(
            {
                "id": f"dashboard-{tag}",
                "name": f"Dashboard-{tag}",
                "kind": "daily",
                "at": s,
                "args": ["-I", str(launcher), "dashboard", "--title", f"{c['router']['name']} dashboard"],
                "description": f"t3po silent dashboard refresh ({s})",
            }
        )
    return jobs


def _split_hhmm(s: str) -> tuple[int, int]:
    parts = s.strip().split(":", 1)
    return int(parts[0]), int(parts[1])


# ---------- Pure platform generators (100% unit-testable on every OS) ----------


def _ps_quote(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def _win_arg_string(args: list[str]) -> str:
    out: list[str] = []
    for a in args:
        if any(ch in a for ch in (" ", '"', "\t")):
            out.append('"' + a.replace('"', '\\"') + '"')
        else:
            out.append(a)
    return " ".join(out)


def windows_task_name(ws_tag: str, job_name: str) -> str:
    return f"t3po-{ws_tag}-{job_name}"


def render_windows_ps(
    root: Path | str,
    cfg: dict[str, Any],
    *,
    action: str = "install",
) -> str:
    """Render an idempotent PowerShell script to install/enable/disable/remove Windows Task Scheduler jobs."""
    r = Path(root).resolve()
    ws_tag = workspace_tag(r)
    jobs = planned_jobs(r, cfg)
    py_exe = str(cfg.get("pythonw_path") or cfg.get("python_path") or sys.executable)

    lines = [
        "Set-StrictMode -Version Latest",
        "$ErrorActionPreference = 'Stop'",
        "$now = Get-Date",
    ]
    if action in ("remove", "disable", "enable"):
        for j in jobs:
            tname = windows_task_name(ws_tag, j["name"])
            lines.append(f"$t = Get-ScheduledTask -TaskName {_ps_quote(tname)} -ErrorAction SilentlyContinue")
            if action == "remove":
                lines.append(
                    f"if ($t) {{ Unregister-ScheduledTask -TaskName {_ps_quote(tname)} -Confirm:$false; Write-Output 'Removed: {tname}' }}"
                )
            elif action == "disable":
                lines.append(
                    f"if ($t) {{ Disable-ScheduledTask -TaskName {_ps_quote(tname)} | Out-Null; Write-Output 'Disabled: {tname}' }}"
                )
            else:
                lines.append(
                    f"if ($t) {{ Enable-ScheduledTask -TaskName {_ps_quote(tname)} | Out-Null; Write-Output 'Enabled: {tname}' }}"
                )
        return "\n".join(lines) + "\n"

    lines.extend(
        [
            '$userId = if ($env:USERDOMAIN) { "$env:USERDOMAIN\\$env:USERNAME" } else { $env:USERNAME }',
            "$principal = New-ScheduledTaskPrincipal -UserId $userId -LogonType Interactive -RunLevel Limited",
            "$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 5)",
        ]
    )
    for j in jobs:
        tname = windows_task_name(ws_tag, j["name"])
        arg_str = _win_arg_string(j["args"])
        lines.append(
            f"$act = New-ScheduledTaskAction -Execute {_ps_quote(py_exe)} -Argument {_ps_quote(arg_str)} -WorkingDirectory {_ps_quote(str(r))}"
        )
        if j["kind"] == "interval":
            mins = int(j["minutes"])
            lines.extend(
                [
                    "$startAt = $now.AddMinutes(1)",
                    f"$trigs = @(New-ScheduledTaskTrigger -Once -At $startAt -RepetitionInterval (New-TimeSpan -Minutes {mins}))",
                ]
            )
        else:
            hh, mm = _split_hhmm(j["at"])
            lines.extend(
                [
                    f"$startAt = $now.Date.AddHours({hh}).AddMinutes({mm})",
                    "if ($startAt -le $now.AddMinutes(1)) { $startAt = $startAt.AddDays(1) }",
                    "$trigs = @(New-ScheduledTaskTrigger -Daily -At $startAt)",
                ]
            )
        lines.append(
            f"Register-ScheduledTask -TaskName {_ps_quote(tname)} -Action $act -Trigger $trigs "
            f"-Principal $principal -Settings $settings -Description {_ps_quote(j['description'])} -Force | Out-Null"
        )
        lines.append(f"Write-Output 'Registered: {tname}'")
    return "\n".join(lines) + "\n"


def render_launchd_plists(root: Path | str, cfg: dict[str, Any]) -> dict[str, str]:
    """Return `{filename.plist: xml_content}` for macOS `~/Library/LaunchAgents/`."""
    r = Path(root).resolve()
    ws_tag = workspace_tag(r)
    jobs = planned_jobs(r, cfg)
    py_exe = str(cfg.get("python_path") or sys.executable)
    log_dir = router_state_dir(r, cfg) / "logs"
    out: dict[str, str] = {}

    for j in jobs:
        label = f"io.t3po.{ws_tag}.{j['id']}"
        argv = [py_exe, *j["args"]]
        args_xml = "\n".join(f"    <string>{xmlutil.escape(a)}</string>" for a in argv)
        if j["kind"] == "interval":
            secs = int(j["minutes"]) * 60
            sched_xml = f"  <key>StartInterval</key>\n  <integer>{secs}</integer>\n  <key>RunAtLoad</key>\n  <true/>"
        else:
            hh, mm = _split_hhmm(j["at"])
            sched_xml = (
                "  <key>StartCalendarInterval</key>\n  <dict>\n"
                f"    <key>Hour</key><integer>{hh}</integer>\n"
                f"    <key>Minute</key><integer>{mm}</integer>\n"
                "  </dict>"
            )
        plist = (
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
            '<plist version="1.0">\n<dict>\n'
            f"  <key>Label</key>\n  <string>{xmlutil.escape(label)}</string>\n"
            "  <key>ProgramArguments</key>\n  <array>\n"
            f"{args_xml}\n  </array>\n"
            f"  <key>WorkingDirectory</key>\n  <string>{xmlutil.escape(str(r))}</string>\n"
            f"{sched_xml}\n"
            f"  <key>StandardOutPath</key>\n  <string>{xmlutil.escape(str(log_dir / (j['id'] + '.out.log')))}</string>\n"
            f"  <key>StandardErrorPath</key>\n  <string>{xmlutil.escape(str(log_dir / (j['id'] + '.err.log')))}</string>\n"
            "</dict>\n</plist>\n"
        )
        out[f"{label}.plist"] = plist
    return out


def _systemd_quote(arg: str) -> str:
    if any(ch in arg for ch in (" ", '"', "'", "\\")):
        return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'
    return arg


def render_systemd_units(root: Path | str, cfg: dict[str, Any]) -> dict[str, str]:
    """Return `{unit_filename: text}` for Linux `~/.config/systemd/user/`."""
    r = Path(root).resolve()
    ws_tag = workspace_tag(r)
    jobs = planned_jobs(r, cfg)
    py_exe = str(cfg.get("python_path") or sys.executable)
    out: dict[str, str] = {}

    for j in jobs:
        unit_base = f"t3po-{ws_tag}-{j['id']}"
        exec_cmd = " ".join(_systemd_quote(x) for x in [py_exe, *j["args"]])
        service = (
            "[Unit]\n"
            f"Description={j['description']}\n\n"
            "[Service]\n"
            "Type=oneshot\n"
            f"WorkingDirectory={_systemd_quote(str(r))}\n"
            f"ExecStart={exec_cmd}\n"
        )
        if j["kind"] == "interval":
            mins = int(j["minutes"])
            timer = (
                "[Unit]\n"
                f"Description=Timer for {j['description']}\n\n"
                "[Timer]\n"
                "OnStartupSec=30s\n"
                f"OnUnitActiveSec={mins}min\n"
                "AccuracySec=15s\n\n"
                "[Install]\n"
                "WantedBy=timers.target\n"
            )
        else:
            hh, mm = _split_hhmm(j["at"])
            timer = (
                "[Unit]\n"
                f"Description=Timer for {j['description']}\n\n"
                "[Timer]\n"
                f"OnCalendar=*-*-* {hh:02d}:{mm:02d}:00\n"
                "Persistent=true\n"
                "AccuracySec=30s\n\n"
                "[Install]\n"
                "WantedBy=timers.target\n"
            )
        out[f"{unit_base}.service"] = service
        out[f"{unit_base}.timer"] = timer
    return out


def render_crontab_block(root: Path | str, cfg: dict[str, Any]) -> str:
    """Render a managed crontab block for Linux environments without `systemd --user`."""
    r = Path(root).resolve()
    ws_tag = workspace_tag(r)
    jobs = planned_jobs(r, cfg)
    py_exe = str(cfg.get("python_path") or sys.executable)
    log_dir = router_state_dir(r, cfg) / "logs"

    def _sh(s: str) -> str:
        return "'" + s.replace("'", "'\"'\"'") + "'"

    lines = [f"# BEGIN t3po:{ws_tag}"]
    for j in jobs:
        cmd = " ".join(_sh(x) for x in [py_exe, *j["args"]])
        logf = _sh(str(log_dir / f"{j['id']}.log"))
        if j["kind"] == "interval":
            mins = max(1, int(j["minutes"]))
            expr = f"*/{mins} * * * *"
        else:
            hh, mm = _split_hhmm(j["at"])
            expr = f"{mm} {hh} * * *"
        lines.append(f"{expr} cd {_sh(str(r))} && {cmd} >> {logf} 2>&1")
    lines.append(f"# END t3po:{ws_tag}")
    return "\n".join(lines) + "\n"


def merge_crontab_text(existing: str, ws_tag: str, block: str | None) -> str:
    """Insert/replace or remove the managed `# BEGIN t3po:<ws_tag>` block cleanly."""
    begin = f"# BEGIN t3po:{ws_tag}"
    end = f"# END t3po:{ws_tag}"
    out_lines: list[str] = []
    skipping = False
    for line in (existing or "").splitlines():
        if line.strip() == begin:
            skipping = True
            continue
        if skipping:
            if line.strip() == end:
                skipping = False
            continue
        out_lines.append(line)
    while out_lines and not out_lines[-1].strip():
        out_lines.pop()
    if block:
        if out_lines:
            out_lines.append("")
        out_lines.extend(block.rstrip("\n").splitlines())
    return ("\n".join(out_lines) + "\n") if out_lines else ""


# ---------- Expected probes registration ----------


def update_expected_probes(root: Path | str, cfg: dict[str, Any], *, remove: bool = False) -> Path:
    r = Path(root)
    rslug = cfg_router_slug(cfg)
    p = router_state_dir(r, cfg) / "expected-probes.json"
    existing: list[dict[str, Any]] = []
    if p.is_file():
        try:
            raw = json.loads(read_text(p))
            if isinstance(raw, list):
                existing = [x for x in raw if isinstance(x, dict)]
        except ValueError:
            existing = []

    kept = [x for x in existing if x.get("probeId") != "digest-gate"]
    if not remove and (cfg.get("scheduler") or {}).get("digest_slots"):
        grace = fmt_iso(now_local(cfg) + dt.timedelta(hours=24))
        kept.insert(0, {"probeId": "digest-gate", "bot": rslug, "graceUntil": grace})
    write_atomic(p, json.dumps(kept, indent=2) + "\n")
    return p


# ---------- Live platform executors ----------


def _detect_backend(preferred: str = "auto") -> str:
    if preferred != "auto":
        return preferred
    if sys.platform == "win32":
        return "windows"
    if sys.platform == "darwin":
        return "macos"
    if shutil.which("systemctl"):
        try:
            r = subprocess.run(["systemctl", "--user", "show-environment"], capture_output=True, timeout=5)
            if r.returncode == 0:
                return "systemd"
        except (OSError, subprocess.TimeoutExpired):
            pass
    return "cron"


def _mark_scheduler_installed(root: Path, cfg: dict[str, Any], backend: str, *, installed: bool) -> None:
    p = router_state_dir(root, cfg) / "scheduler-installed.json"
    if not installed:
        if p.exists():
            p.unlink()
        return
    write_atomic(
        p,
        json.dumps({"installed": True, "backend": backend, "updatedAt": fmt_iso(now_local(cfg))}, indent=2) + "\n",
    )


def parse_launchctl_print(text: str) -> dict[str, Any]:
    """Parse `launchctl print gui/<uid>/<label>` output into `{state, lastTaskResult}`."""
    low = (text or "").lower()
    if "disabled = true" in low:
        return {"state": "disabled", "lastTaskResult": None}
    rc = 0
    m_rc = re.search(r"last exit code\s*=\s*(-?\d+)", low)
    if m_rc:
        rc = int(m_rc.group(1))
    return {"state": "ready", "lastTaskResult": rc}


def _parse_systemd_props(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in (text or "").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _parse_systemd_timestamp(val: str | None) -> str | None:
    s = (val or "").strip()
    if not s or s.lower() in ("n/a", "0", ""):
        return None
    # Typical systemd timestamps: "Mon 2026-06-01 08:30:00 UTC" or "2026-06-01 08:30:00 +1000"
    m = re.search(r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2}:\d{2})", s)
    if not m:
        return None
    iso_naive = f"{m.group(1)}T{m.group(2)}"
    if "UTC" in s.upper() or "GMT" in s.upper():
        return iso_naive + "Z"
    m_off = re.search(r"([+-])(\d{2}):?(\d{2})\b", s)
    if m_off:
        return f"{iso_naive}{m_off.group(1)}{m_off.group(2)}:{m_off.group(3)}"
    # Fallback: treat as local system wall-clock time converted to UTC
    try:
        local_dt = dt.datetime.fromisoformat(iso_naive).astimezone()
        return fmt_utc(local_dt)
    except ValueError:
        return None


def parse_systemd_show(timer_text: str, svc_text: str = "") -> dict[str, Any]:
    """Parse `systemctl --user show` outputs for a `.timer` and its paired `.service`."""
    tp = _parse_systemd_props(timer_text)
    sp = _parse_systemd_props(svc_text)

    timer_state = tp.get("ActiveState", "").lower()
    if timer_state in ("active", "waiting", "running"):
        state = "ready"
    elif timer_state:
        state = timer_state
    else:
        state = "inactive"

    svc_result = sp.get("Result", "").lower()
    svc_state = sp.get("ActiveState", "").lower()
    rc: int = 0
    if "ExecMainStatus" in sp:
        try:
            rc = int(sp["ExecMainStatus"])
        except ValueError:
            rc = 0
    if svc_state == "failed" or (svc_result and svc_result not in ("success", "done")):
        state = "error"
        if rc == 0:
            rc = 1

    last_run = _parse_systemd_timestamp(sp.get("ExecMainExitTimestamp")) or _parse_systemd_timestamp(
        tp.get("LastTriggerUSec")
    )
    out: dict[str, Any] = {"state": state, "lastTaskResult": rc}
    if last_run:
        out["lastRunTime"] = last_run
    return out


def _query_macos_tasks(
    plists: dict[str, str], agents_dir: Path, uid: int, log_dir: Path | None = None
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for fname in plists:
        fp = agents_dir / fname
        label = fname[:-6]
        if not fp.is_file():
            out.append({"taskName": fname, "state": "missing"})
            continue
        r = subprocess.run(["launchctl", "print", f"gui/{uid}/{label}"], capture_output=True, text=True, timeout=10)
        if r.returncode != 0:
            out.append({"taskName": fname, "state": "disabled"})
            continue
        parsed = parse_launchctl_print(r.stdout or "")
        rec: dict[str, Any] = {"taskName": fname, **parsed}
        # Best-effort lastRunTime from the job's stdout/stderr log mtime (for stale-dispatch checks)
        if log_dir is not None and label.endswith(".dispatch"):
            mtimes = [
                p.stat().st_mtime for p in (log_dir / "dispatch.out.log", log_dir / "dispatch.err.log") if p.is_file()
            ]
            if mtimes:
                rec["lastRunTime"] = fmt_utc(dt.datetime.fromtimestamp(max(mtimes), tz=dt.timezone.utc))
        out.append(rec)
    return out


def _query_systemd_tasks(timers: list[str], unit_dir: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for tname in timers:
        if not (unit_dir / tname).is_file():
            out.append({"taskName": tname, "state": "missing"})
            continue
        r_en = subprocess.run(["systemctl", "--user", "is-enabled", tname], capture_output=True, text=True, timeout=10)
        en = (r_en.stdout or "").strip().lower()
        if r_en.returncode != 0 or en in ("disabled", "masked", "static"):
            out.append({"taskName": tname, "state": "disabled"})
            continue
        r_tshow = subprocess.run(
            ["systemctl", "--user", "show", tname, "-p", "ActiveState", "-p", "LastTriggerUSec"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        svc = tname[:-6] + ".service" if tname.endswith(".timer") else tname
        r_sshow = subprocess.run(
            [
                "systemctl",
                "--user",
                "show",
                svc,
                "-p",
                "ActiveState",
                "-p",
                "Result",
                "-p",
                "ExecMainStatus",
                "-p",
                "ExecMainExitTimestamp",
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        parsed = parse_systemd_show(r_tshow.stdout or "", r_sshow.stdout or "")
        out.append({"taskName": tname, **parsed})
    return out


def manage_scheduler(
    root: Path | str,
    action: str,
    *,
    dry_run: bool = False,
    backend: str = "auto",
) -> dict[str, Any]:
    """Install, enable, disable, remove, or inspect OS scheduler jobs (respecting `t3-only` mode)."""
    r = Path(root).resolve()
    cfg = load_config(r)
    mode = str((cfg.get("scheduler") or {}).get("mode") or "os")
    ws_tag = workspace_tag(r)

    if mode == "t3-only" and action in ("install", "enable"):
        return {
            "mode": "t3-only",
            "action": action,
            "backend": "none",
            "detail": "Workspace is configured for `t3-only` mode (no OS background tasks). Switch `scheduler.mode` to `os` in config.json to enable OS scheduling.",
            "jobs": planned_jobs(r, cfg),
        }

    be = _detect_backend(backend)
    jobs = planned_jobs(r, cfg)

    if be == "windows":
        ps_script = render_windows_ps(
            r, cfg, action=action if action in ("install", "enable", "disable", "remove") else "install"
        )
        if dry_run or action == "plan":
            return {
                "mode": mode,
                "action": action,
                "backend": be,
                "dryRun": True,
                "workspaceTag": ws_tag,
                "jobs": jobs,
                "preview": ps_script,
            }
        if action == "status":
            return {"mode": mode, "action": action, "backend": be, "tasks": query_windows_tasks(r, cfg)}
        ps_exe = os.path.join(
            os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
        )
        if not os.path.isfile(ps_exe):
            ps_exe = "powershell"
        res = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", ps_script],
            capture_output=True,
            text=True,
            timeout=60,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if res.returncode != 0:
            raise RuntimeError(f"PowerShell scheduler {action} failed: {res.stderr.strip() or res.stdout.strip()}")
        if action in ("install", "remove"):
            update_expected_probes(r, cfg, remove=(action == "remove"))
            _mark_scheduler_installed(r, cfg, be, installed=(action == "install"))
        return {"mode": mode, "action": action, "backend": be, "output": res.stdout.strip(), "jobs": len(jobs)}

    if be == "macos":
        plists = render_launchd_plists(r, cfg)
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        uid = os.getuid() if hasattr(os, "getuid") else 501
        if dry_run or action == "plan":
            return {
                "mode": mode,
                "action": action,
                "backend": be,
                "dryRun": True,
                "targetDir": str(agents_dir),
                "files": list(plists.keys()),
                "preview": plists,
            }
        if action == "status":
            log_dir = router_state_dir(r, cfg) / "logs"
            return {
                "mode": mode,
                "action": action,
                "backend": be,
                "tasks": _query_macos_tasks(plists, agents_dir, uid, log_dir=log_dir),
            }
        log_dir = router_state_dir(r, cfg) / "logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        agents_dir.mkdir(parents=True, exist_ok=True)
        for fname, content in plists.items():
            fp = agents_dir / fname
            label = fname[:-6]
            if action == "install":
                subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
                subprocess.run(["launchctl", "enable", f"gui/{uid}/{label}"], capture_output=True)
                write_atomic(fp, content)
                subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(fp)], check=True, capture_output=True)
            elif action == "remove":
                subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
                if fp.exists():
                    fp.unlink()
            elif action == "disable":
                subprocess.run(["launchctl", "disable", f"gui/{uid}/{label}"], capture_output=True)
                subprocess.run(["launchctl", "bootout", f"gui/{uid}/{label}"], capture_output=True)
            elif action == "enable":
                subprocess.run(["launchctl", "enable", f"gui/{uid}/{label}"], capture_output=True)
                if fp.is_file():
                    subprocess.run(["launchctl", "bootstrap", f"gui/{uid}", str(fp)], capture_output=True)
        if action in ("install", "remove"):
            update_expected_probes(r, cfg, remove=(action == "remove"))
            _mark_scheduler_installed(r, cfg, be, installed=(action == "install"))
        return {"mode": mode, "action": action, "backend": be, "files": list(plists.keys())}

    if be == "systemd":
        units = render_systemd_units(r, cfg)
        unit_dir = Path.home() / ".config" / "systemd" / "user"
        timers = sorted(k for k in units if k.endswith(".timer"))
        if dry_run or action == "plan":
            return {
                "mode": mode,
                "action": action,
                "backend": be,
                "dryRun": True,
                "targetDir": str(unit_dir),
                "files": list(units.keys()),
                "preview": units,
            }
        if action == "status":
            return {"mode": mode, "action": action, "backend": be, "tasks": _query_systemd_tasks(timers, unit_dir)}
        unit_dir.mkdir(parents=True, exist_ok=True)
        if action == "install":
            for fname, content in units.items():
                write_atomic(unit_dir / fname, content)
            subprocess.run(["systemctl", "--user", "daemon-reload"], check=True, capture_output=True)
            subprocess.run(["systemctl", "--user", "enable", "--now", *timers], check=True, capture_output=True)
            update_expected_probes(r, cfg, remove=False)
            _mark_scheduler_installed(r, cfg, be, installed=True)
        elif action == "remove":
            subprocess.run(["systemctl", "--user", "disable", "--now", *timers], capture_output=True)
            for fname in units:
                fp = unit_dir / fname
                if fp.exists():
                    fp.unlink()
            subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True)
            update_expected_probes(r, cfg, remove=True)
            _mark_scheduler_installed(r, cfg, be, installed=False)
        elif action == "disable":
            subprocess.run(["systemctl", "--user", "disable", "--now", *timers], capture_output=True)
        elif action == "enable":
            subprocess.run(["systemctl", "--user", "enable", "--now", *timers], capture_output=True)
        return {"mode": mode, "action": action, "backend": be, "timers": timers}

    # cron fallback
    block = render_crontab_block(r, cfg)
    if dry_run or action == "plan":
        return {
            "mode": mode,
            "action": action,
            "backend": "cron",
            "dryRun": True,
            "workspaceTag": ws_tag,
            "preview": block,
        }
    cur_res = subprocess.run(["crontab", "-l"], capture_output=True, text=True)
    current = cur_res.stdout if cur_res.returncode == 0 else ""
    if action == "status":
        installed = f"# BEGIN t3po:{ws_tag}" in current
        return {
            "mode": mode,
            "action": action,
            "backend": "cron",
            "tasks": [{"taskName": f"cron:{ws_tag}", "state": "ready" if installed else "missing"}],
        }
    log_dir = router_state_dir(r, cfg) / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    new_tab = merge_crontab_text(current, ws_tag, block if action in ("install", "enable") else None)
    subprocess.run(["crontab", "-"], input=new_tab, text=True, check=True)
    if action in ("install", "remove"):
        update_expected_probes(r, cfg, remove=(action == "remove"))
        _mark_scheduler_installed(r, cfg, "cron", installed=(action == "install"))
    return {"mode": mode, "action": action, "backend": "cron", "workspaceTag": ws_tag}


def query_windows_tasks(root: Path | str, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    ws_tag = workspace_tag(root)
    prefix = f"t3po-{ws_tag}-"
    expected = [windows_task_name(ws_tag, j["name"]) for j in planned_jobs(root, cfg)]
    ps_exe = os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0", "powershell.exe"
    )
    if not os.path.isfile(ps_exe):
        ps_exe = "powershell"
    script = (
        f"Get-ScheduledTask -TaskName {_ps_quote(prefix + '*')} -ErrorAction SilentlyContinue | ForEach-Object {{ "
        "$i = Get-ScheduledTaskInfo -TaskName $_.TaskName -TaskPath $_.TaskPath; "
        "[pscustomobject]@{taskName=$_.TaskName; state=$_.State.ToString(); "
        "lastTaskResult=[int64]$i.LastTaskResult; lastRunTime=$i.LastRunTime.ToString('yyyy-MM-ddTHH:mm:ssK')} "
        "} | ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(
            [ps_exe, "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            timeout=20,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        if r.returncode != 0:
            return [{"taskName": prefix + "*", "state": "error", "lastTaskResult": r.returncode}]
        raw = (r.stdout or "").strip()
        rows: list[dict[str, Any]] = []
        if raw:
            got = json.loads(raw)
            rows = got if isinstance(got, list) else ([got] if isinstance(got, dict) else [])
        found = {str(x.get("taskName") or "") for x in rows if isinstance(x, dict)}
        for req in expected:
            if req not in found:
                rows.append({"taskName": req, "state": "missing", "lastTaskResult": -1})
        return rows
    except (OSError, ValueError, subprocess.TimeoutExpired) as e:
        return [{"taskName": prefix + "*", "state": "error", "lastTaskResult": -1, "error": type(e).__name__}]
