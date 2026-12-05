#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Swap a freshly built index in for the live one without stopping the portal.

Usage (from the project root):
    py portal/swap_db.py portal/gazettes_new.db portal/gazettes.db

The portal opens a short-lived SQLite connection per request, so the live file
is only briefly held; the replace is retried until it goes through. The new
file is first switched out of WAL mode so no -wal/-shm sidecars travel with it,
and the previous index is kept as gazettes_prev.db for rollback.
"""

from __future__ import annotations

import shutil
import sqlite3
import sys
import time
from pathlib import Path


def main(argv: list[str]) -> int:
    if len(argv) != 3:
        print(__doc__)
        return 2
    new, live = Path(argv[1]).resolve(), Path(argv[2]).resolve()
    if not new.is_file():
        print(f"New index not found: {new}")
        return 1

    conn = sqlite3.connect(new)
    records = conn.execute("SELECT COUNT(*) FROM gazettes").fetchone()[0]
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.execute("PRAGMA journal_mode = DELETE")
    conn.close()
    if records == 0:
        print("New index is empty; not swapping.")
        return 1

    if live.is_file():
        backup = live.with_name(live.stem + "_prev" + live.suffix)
        shutil.copy2(live, backup)
        print(f"Previous index kept as {backup}")

    for attempt in range(60):
        try:
            new.replace(live)
            print(f"Live index is now {live} ({records} records).")
            return 0
        except PermissionError:
            time.sleep(1)  # a request has the file open; try again
    print("Could not replace the live index (file kept busy for 60 s). Stop the portal and retry.")
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
