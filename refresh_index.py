#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Rebuild the search index from data/ and swap it in WITHOUT stopping the portal.

Same steps as refresh_index.bat, but runs on Linux (VPS) and Windows:
  1. build portal/gazettes_new.db from data/gazette_index.csv
  2. extract text for any new PDFs (resumable, cached in portal/text.db)
  3. rebuild with that text
  4. swap it live (portal/swap_db.py keeps the old one as gazettes_prev.db)

Usage: python refresh_index.py [--workers 3]
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
NEW_DB = ROOT / "portal" / "gazettes_new.db"
LIVE_DB = ROOT / "portal" / "gazettes.db"


def step(*args: str) -> None:
    cmd = [sys.executable, *args]
    print("$", " ".join(cmd), flush=True)
    if subprocess.call(cmd, cwd=ROOT) != 0:
        raise SystemExit(f"Refresh failed at: {' '.join(args)}. The live index was not changed.")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workers", type=int, default=3, help="text extraction workers")
    args = ap.parse_args()

    step("portal/build_db.py", "--db", str(NEW_DB))
    step("portal/extract_text.py", "--src-db", str(NEW_DB), "--workers", str(args.workers))
    step("portal/build_db.py", "--db", str(NEW_DB))
    step("portal/swap_db.py", str(NEW_DB), str(LIVE_DB))
    print("\nIndex refreshed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
