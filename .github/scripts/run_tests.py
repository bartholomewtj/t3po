"""Run each tests/test_*.py in its own process, one per CPU at a time. Standard library only.

The same tests as `python -m unittest discover -s tests -v`. Fails if a file fails, or if the files
together ran a different number of tests than discovery finds.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TESTS = ROOT / "tests"


def run(path: Path) -> tuple[Path, int, int, float, str]:
    start = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-p", path.name, "-v"],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        encoding="utf-8",
        errors="replace",
    )
    ran = re.findall(r"^Ran (\d+) tests? in ", done.stdout, re.M)
    return path, done.returncode, int(ran[-1]) if ran else 0, time.monotonic() - start, done.stdout


def main() -> int:
    expected = unittest.defaultTestLoader.discover(str(TESTS)).countTestCases()
    # Largest first, so a long file doesn't start last.
    files = sorted(TESTS.glob("test_*.py"), key=lambda p: p.stat().st_size, reverse=True)
    total, failed, times = 0, [], []
    with ThreadPoolExecutor(os.cpu_count() or 2) as pool:
        for path, code, ran, seconds, output in pool.map(run, files):
            print(f"::group::{path.name}: {ran} tests in {seconds:.1f} s, exit {code}\n{output}\n::endgroup::")
            total += ran
            times.append(f"{path.name} {seconds:.1f} s")
            if code:
                failed.append(path.name)
    print(f"{total} of {expected} tests ran, on {os.cpu_count()} CPUs: " + ", ".join(times))
    if failed:
        print("::error::Failed: " + ", ".join(failed))
    if total != expected:
        print(f"::error::Discovery finds {expected} tests, but {total} ran")
    return 1 if failed or total != expected else 0


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.exit(main())
