#!/usr/bin/env python3
"""CLI wrapper for Product Hub offline evaluation & scale benchmark runner."""

from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from product_intel.offline_eval import main

if __name__ == "__main__":
    raise SystemExit(main())
