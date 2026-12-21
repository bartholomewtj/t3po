"""Automated privacy & secret hygiene gate for CI.

Checks that no hardcoded local machine paths, personal email addresses, or webhook/API tokens
are committed to the repository. Supports an optional `T3PO_PRIVACY_DENYLIST` env var
(comma-separated case-insensitive substrings) for extra local pre-push sweeps without storing
personal terms inside the public test suite.
"""

from __future__ import annotations

import os
import re
import unittest
from pathlib import Path

from _helpers import REPO_ROOT

_GENERIC_FORBIDDEN: list[tuple[str, re.Pattern[str]]] = [
    ("hardcoded-win-users", re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._-]+", re.I)),
    ("hardcoded-win-python", re.compile(r"C:\\Python\d+", re.I)),
    ("hardcoded-workspace-root", re.compile(r"C:[\\/]+OS[\\/]", re.I)),
    ("hardcoded-mac-user", re.compile(r"/Users/[A-Za-z0-9._-]+/")),
    ("hardcoded-linux-home", re.compile(r"/home/(?!user\b)[A-Za-z0-9._-]+/")),
    (
        "personal-email-domain",
        re.compile(r"[A-Za-z0-9._%+-]+@(?:gmail|outlook|hotmail|yahoo|icloud|protonmail)\.com", re.I),
    ),
    (
        "secret-token-prefix",
        re.compile(r"\b(?:sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{16,})\b"),
    ),
]

_SKIP_DIRS = {
    ".git",
    "__pycache__",
    ".pytest_cache",
    ".ruff_cache",
    ".mypy_cache",
    ".venv",
    "venv",
    "dist",
    "build",
    ".eggs",
}
_TEXT_EXTS = {".py", ".md", ".yml", ".yaml", ".toml", ".json", ".txt", ".sh", ".ps1", ".html", ".css", ""}


class PrivacyHygieneTests(unittest.TestCase):
    def test_no_hardcoded_local_paths_personal_emails_or_tokens(self) -> None:
        self_path = Path(__file__).resolve()
        patterns = list(_GENERIC_FORBIDDEN)

        extra_raw = os.environ.get("T3PO_PRIVACY_DENYLIST", "").strip()
        if extra_raw:
            for idx, term in enumerate(t.strip() for t in extra_raw.split(",") if t.strip()):
                patterns.append((f"env-denylist-{idx}", re.compile(re.escape(term), re.I)))

        allow_url = os.environ.get("T3PO_PRIVACY_ALLOW_URL", "").strip()
        findings: list[str] = []

        for path in sorted(REPO_ROOT.rglob("*")):
            if any(part in _SKIP_DIRS for part in path.parts):
                continue
            if not path.is_file() or path.resolve() == self_path:
                continue
            if path.suffix.lower() not in _TEXT_EXTS:
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue

            sanitized = text.replace(allow_url, "https://example.com/repo") if allow_url else text
            rel = path.relative_to(REPO_ROOT).as_posix()
            for lineno, line in enumerate(sanitized.splitlines(), 1):
                for label, rx in patterns:
                    if rx.search(line):
                        findings.append(f"{rel}:{lineno} matched [{label}]: {line.strip()[:120]}")

        self.assertEqual(findings, [], "Privacy hygiene violations found:\n" + "\n".join(findings))


if __name__ == "__main__":
    unittest.main()
