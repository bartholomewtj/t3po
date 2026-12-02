#!/usr/bin/env python3
"""Zero-install CLI launcher for t3po (works with `python -I t3po_cli.py ...`)."""
from __future__ import annotations

import os
import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from t3po.cli import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
