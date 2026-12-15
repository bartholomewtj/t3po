"""Cross-platform OS adapters (Windows, macOS, Linux) using Python stdlib only.

Covers:
  - System memory telemetry (`system_memory`)
  - Local T3 Code process liveness (`is_t3_running`)
  - T3 runtime version detection (`detect_t3_version`)
  - Permission-hardened secret storage (`write_secret_file`, `load_webhook_url`)
"""

from __future__ import annotations

import ctypes
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

from .core import BOT_SLUG_RE, write_atomic

GB = 1024**3


# ---------- Windows ctypes structs ----------

if sys.platform == "win32":
    import ctypes.wintypes as wt

    class _PERFINFO(ctypes.Structure):
        _fields_ = [
            ("cb", wt.DWORD),
            ("commit_total", ctypes.c_size_t),
            ("commit_limit", ctypes.c_size_t),
            ("commit_peak", ctypes.c_size_t),
            ("phys_total", ctypes.c_size_t),
            ("phys_avail", ctypes.c_size_t),
            ("cache", ctypes.c_size_t),
            ("kernel_total", ctypes.c_size_t),
            ("kernel_paged", ctypes.c_size_t),
            ("kernel_nonpaged", ctypes.c_size_t),
            ("page_size", ctypes.c_size_t),
            ("handles", wt.DWORD),
            ("procs", wt.DWORD),
            ("threads", wt.DWORD),
        ]

    class _PE32(ctypes.Structure):
        _fields_ = [
            ("size", wt.DWORD),
            ("usage", wt.DWORD),
            ("pid", wt.DWORD),
            ("heap", ctypes.c_size_t),
            ("module", wt.DWORD),
            ("threads", wt.DWORD),
            ("ppid", wt.DWORD),
            ("pri", ctypes.c_long),
            ("flags", wt.DWORD),
            ("exe", ctypes.c_wchar * 260),
        ]


# ---------- Pure parsers (unit-testable on every OS) ----------


def parse_proc_meminfo(text: str) -> dict[str, float] | None:
    """Parse Linux `/proc/meminfo` text into `{commit_frac, free_gb, total_gb}`."""
    vals_kb: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            vals_kb[key.strip()] = int(parts[0])
        except ValueError:
            continue
    total_kb = vals_kb.get("MemTotal")
    if not total_kb or total_kb <= 0:
        return None
    avail_kb = vals_kb.get("MemAvailable")
    if avail_kb is None:
        avail_kb = vals_kb.get("MemFree", 0) + vals_kb.get("Buffers", 0) + vals_kb.get("Cached", 0)
    avail_kb = max(0, min(avail_kb, total_kb))
    used_frac = (total_kb - avail_kb) / total_kb
    # Include swap pressure if CommitLimit/Committed_AS are both meaningful
    commit_limit = vals_kb.get("CommitLimit", 0)
    committed_as = vals_kb.get("Committed_AS", 0)
    if commit_limit > 0 and committed_as > 0:
        commit_frac = max(used_frac, min(1.0, committed_as / commit_limit))
    else:
        commit_frac = used_frac
    return {
        "commit_frac": commit_frac,
        "free_gb": (avail_kb * 1024) / GB,
        "total_gb": (total_kb * 1024) / GB,
    }


def parse_macos_vm_stat(vm_stat_text: str, total_bytes: int) -> dict[str, float] | None:
    """Parse macOS `vm_stat` output + `hw.memsize` bytes into `{commit_frac, free_gb, total_gb}`."""
    if total_bytes <= 0:
        return None
    page_size = 4096
    m_ps = re.search(r"page size of (\d+) bytes", vm_stat_text, re.I)
    if m_ps:
        page_size = int(m_ps.group(1))
    pages: dict[str, int] = {}
    for line in vm_stat_text.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        m_num = re.search(r"(\d+)", v.replace(".", "").strip())
        if m_num:
            pages[k.strip().lower()] = int(m_num.group(1))
    if not pages:
        return None
    avail_pages = (
        pages.get("pages free", 0)
        + pages.get("pages inactive", 0)
        + pages.get("pages speculative", 0)
        + pages.get("pages purgeable", 0)
    )
    avail_bytes = max(0, min(avail_pages * page_size, total_bytes))
    used_frac = (total_bytes - avail_bytes) / total_bytes
    return {
        "commit_frac": used_frac,
        "free_gb": avail_bytes / GB,
        "total_gb": total_bytes / GB,
    }


# ---------- Live OS memory & process checks ----------


def _memory_windows() -> dict[str, float] | None:
    if sys.platform == "win32":
        try:
            p = _PERFINFO()
            p.cb = ctypes.sizeof(p)
            if not ctypes.windll.kernel32.K32GetPerformanceInfo(ctypes.byref(p), p.cb):
                return None
            if not p.commit_limit or not p.page_size:
                return None
            return {
                "commit_frac": p.commit_total / p.commit_limit,
                "free_gb": (p.phys_avail * p.page_size) / GB,
                "total_gb": (p.phys_total * p.page_size) / GB,
            }
        except Exception:  # noqa: BLE001
            return None
    return None


def _memory_linux() -> dict[str, float] | None:
    try:
        text = Path("/proc/meminfo").read_text(encoding="utf-8", errors="replace")
        return parse_proc_meminfo(text)
    except OSError:
        return None


def _memory_macos() -> dict[str, float] | None:
    try:
        r_tot = subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True, timeout=5)
        if r_tot.returncode != 0:
            return None
        total_bytes = int(r_tot.stdout.strip())
        r_vm = subprocess.run(["vm_stat"], capture_output=True, text=True, timeout=5)
        if r_vm.returncode != 0:
            return None
        return parse_macos_vm_stat(r_vm.stdout, total_bytes)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None


def system_memory() -> dict[str, float] | None:
    """Return `{commit_frac, free_gb, total_gb}` or None (fail conservative)."""
    if sys.platform == "win32":
        return _memory_windows()
    if sys.platform == "darwin":
        return _memory_macos()
    if sys.platform.startswith("linux"):
        return _memory_linux()
    return None


def match_t3_process_name(name_or_cmd: str, argv0: str | None = None) -> bool:
    """True if a process executable or command line looks like the local T3 Code runtime."""
    raw = (name_or_cmd or "").strip()
    low = raw.lower()
    if not low and not argv0:
        return False
    # Check explicit argv0 / executable first (handles processes invoked with CLI flags!)
    candidates = []
    if argv0:
        candidates.append(argv0.strip().lower())
    if low:
        candidates.append(low)
        first_tok = low.split(None, 1)[0]
        if first_tok and first_tok != low:
            candidates.append(first_tok)
    for cand in candidates:
        base = os.path.basename(cand.replace("\\", "/"))
        if base in ("t3.exe", "t3", "t3-code", "t3 code", "t3-code.exe", "t3 code.exe"):
            return True
    if "/t3 code.app/" in low or "/.t3/runtime/" in low or "\\.t3\\runtime\\" in low:
        return True
    return False


def _t3_running_windows() -> bool:
    if sys.platform == "win32":
        try:
            k = ctypes.windll.kernel32
            k.CreateToolhelp32Snapshot.restype = wt.HANDLE
            snap = k.CreateToolhelp32Snapshot(2, 0)
            if not snap or snap == wt.HANDLE(-1).value:
                return False
            try:
                e = _PE32()
                e.size = ctypes.sizeof(e)
                ok = k.Process32FirstW(snap, ctypes.byref(e))
                while ok:
                    if match_t3_process_name(e.exe or "", argv0=e.exe or ""):
                        return True
                    ok = k.Process32NextW(snap, ctypes.byref(e))
                return False
            finally:
                k.CloseHandle(snap)
        except Exception:  # noqa: BLE001
            return False
    return False


def _t3_running_linux() -> bool:
    proc = Path("/proc")
    if proc.is_dir():
        for entry in proc.iterdir():
            if not entry.name.isdigit():
                continue
            try:
                comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                if match_t3_process_name(comm, argv0=comm):
                    return True
                raw_cmd = (entry / "cmdline").read_bytes()
                if raw_cmd:
                    parts = [p.decode("utf-8", errors="replace") for p in raw_cmd.split(b"\x00") if p]
                    if parts and match_t3_process_name(" ".join(parts), argv0=parts[0]):
                        return True
            except OSError:
                continue
        return False
    return _t3_running_unix_ps()


def _t3_running_unix_ps() -> bool:
    try:
        r_comm = subprocess.run(["ps", "-ax", "-o", "comm="], capture_output=True, text=True, timeout=5)
        if r_comm.returncode == 0:
            for line in r_comm.stdout.splitlines():
                if match_t3_process_name(line, argv0=line):
                    return True
        r_args = subprocess.run(["ps", "-ax", "-o", "args="], capture_output=True, text=True, timeout=5)
        if r_args.returncode != 0:
            return False
        for line in r_args.stdout.splitlines():
            s = line.strip()
            if not s:
                continue
            if match_t3_process_name(s, argv0=s.split(None, 1)[0]):
                return True
        return False
    except (OSError, subprocess.TimeoutExpired):
        return False


def is_t3_running() -> bool:
    """True when the local T3 Code app/runtime is active."""
    if os.environ.get("T3PO_ASSUME_T3_ALIVE") == "1":
        return True
    if sys.platform == "win32":
        return _t3_running_windows()
    if sys.platform.startswith("linux"):
        return _t3_running_linux()
    return _t3_running_unix_ps()


def detect_t3_version(versions_dir: Path | str | None = None) -> str:
    """Return the newest folder name under `~/.t3/runtime/versions`, or 'unknown'."""
    d = Path(versions_dir) if versions_dir else (Path.home() / ".t3" / "runtime" / "versions")
    if not d.is_dir():
        return "unknown"
    subdirs = [p for p in d.iterdir() if p.is_dir()]
    if not subdirs:
        return "unknown"
    newest = max(subdirs, key=lambda p: p.stat().st_mtime)
    return newest.name


# ---------- Permission-hardened secrets ----------


def _harden_permissions(path: Path, *, is_dir: bool = False) -> None:
    if sys.platform != "win32":
        try:
            os.chmod(path, stat.S_IRWXU if is_dir else (stat.S_IRUSR | stat.S_IWUSR))
        except OSError:
            pass
        return
    # Best-effort user-only ACL on Windows without ever failing in restricted shells.
    user = os.environ.get("USERNAME")
    if not user:
        return
    domain = os.environ.get("USERDOMAIN")
    principal = f"{domain}\\{user}" if domain else user
    icacls = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "icacls.exe"
    if not icacls.is_file():
        return
    perm = "(OI)(CI)F" if is_dir else "F"
    try:
        subprocess.run(
            [str(icacls), str(path), "/inheritance:r", "/grant:r", f"{principal}:{perm}"],
            capture_output=True,
            timeout=10,
            creationflags=0x08000000,
        )
    except (OSError, subprocess.TimeoutExpired):
        pass


def secret_wake_path(bot_slug: str, secrets_dir: Path) -> Path:
    slug = (bot_slug or "").strip().lower()
    if not BOT_SLUG_RE.match(slug):
        raise ValueError(f"invalid bot slug for secret path: {bot_slug!r}")
    return Path(secrets_dir) / f"wake-{slug}-url"


def validate_webhook_url(url: str) -> str:
    cleaned = (url or "").strip()
    if not (cleaned.startswith("https://") or cleaned.startswith("http://")):
        raise ValueError("webhook URL must start with https:// or http://")
    if any(c in cleaned for c in "\r\n \t"):
        raise ValueError("webhook URL must not contain whitespace or newlines")
    return cleaned


def write_secret_file(path: Path, value: str) -> Path:
    """Atomically store a secret value outside the workspace with strict user-only permissions."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _harden_permissions(target.parent, is_dir=True)
    write_atomic(target, value.strip() + "\n")
    _harden_permissions(target, is_dir=False)
    return target


def load_webhook_url(bot_slug: str, secrets_dir: Path) -> str | None:
    """Read `<secrets_dir>/wake-<bot>-url`. Never print or log its value."""
    p = secret_wake_path(bot_slug, secrets_dir)
    try:
        raw = p.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return None
    try:
        return validate_webhook_url(raw)
    except ValueError:
        return None


def platform_summary() -> dict[str, Any]:
    """Structured diagnostic summary used by `t3po preflight` and `t3po doctor`."""
    mem = system_memory()
    return {
        "platform": sys.platform,
        "python": sys.version.split()[0],
        "python_executable": sys.executable,
        "t3_running": is_t3_running(),
        "t3_version": detect_t3_version(),
        "memory": mem,
    }
