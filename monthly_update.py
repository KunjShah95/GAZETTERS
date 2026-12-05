#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Monthly gazette update: scrape new gazettes, refresh the index, store in R2.

Run by cron / a systemd timer on the VPS (deploy/), the "GazetteMonthlyUpdate"
Windows scheduled task (register_monthly_task.bat), or by hand:

    py monthly_update.py                 # last 45 days (overlap is deduplicated)
    py monthly_update.py --days 90
    py monthly_update.py --skip-r2       # local only

Steps
  1. Metadata for the date window -> data/monthly/ (its own state, so it never
     disturbs the main resumable scrape in data/).
  2. Merge rows not already in data/gazette_index.csv (key: cdbid, else docid).
  3. Download the missing PDFs into data/pdfs (scraper --pdf-only).
  4. refresh_index.py: extract text, rebuild, swap the live index (Linux + Windows).
  5. If R2 is configured (.env): upload new PDFs to the bucket, optionally prune
     local copies (R2_PRUNE_LOCAL=1), and upload CSV + databases.

Do not run this while run_44k.bat is scraping into data/; the script checks
for that and exits.
"""

from __future__ import annotations

import argparse
import logging
import os
import subprocess
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
MONTHLY = DATA / "monthly"
LOCK = DATA / "monthly_update.lock"
PY = sys.executable

sys.path.insert(0, str(ROOT))
from gazette_scraper import load_rows, save_rows  # noqa: E402
import r2_store  # noqa: E402

log = logging.getLogger("monthly")


def run(cmd: list[str]) -> None:
    log.info("$ %s", " ".join(cmd))
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        raise RuntimeError(f"command failed ({result.returncode}): {' '.join(cmd)}")


def main_scrape_running() -> bool:
    """True if another gazette_scraper.py process is running (e.g. run_44k.bat)."""
    if os.name != "nt":
        out = subprocess.run(["pgrep", "-af", "gazette_scraper.py"], capture_output=True, text=True).stdout
        return bool(out.strip())
    ps = (
        "Get-CimInstance Win32_Process -Filter \"Name like 'py%'\" | "
        "Where-Object { $_.CommandLine -like '*gazette_scraper.py*' } | "
        "Measure-Object | Select-Object -ExpandProperty Count"
    )
    out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True).stdout
    return out.strip() not in ("", "0")


def row_key(row: dict) -> str:
    return (row.get("cdbid") or "").strip() or (row.get("docid") or "").strip()


def merge(main_csv: Path, new_csv: Path) -> int:
    rows = load_rows(main_csv)
    seen = {row_key(r) for r in rows}
    seen.discard("")
    added = 0
    for row in load_rows(new_csv):
        key = row_key(row)
        if not key or key in seen:
            continue
        for field in ("pdf_file", "pdf_status", "file_size", "downloaded_at", "error"):
            row[field] = ""
        rows.append(row)
        seen.add(key)
        added += 1
    if added:
        for i, row in enumerate(rows, 1):
            row["sr_no"] = str(i)
        save_rows(main_csv, rows)
    log.info("Merged %d new gazettes into %s (%d total)", added, main_csv.name, len(rows))
    return added


def acquire_lock() -> bool:
    if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 2 * 86400:
        return False
    LOCK.write_text(str(os.getpid()), encoding="utf-8")
    return True


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--days", type=int, default=45, help="look-back window in days (default 45)")
    p.add_argument("--skip-r2", action="store_true", help="do not upload to R2")
    p.add_argument("--workers", type=int, default=3)
    args = p.parse_args(argv)

    DATA.mkdir(exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(DATA / "monthly_update.log", encoding="utf-8")],
    )

    if main_scrape_running():
        log.error("gazette_scraper.py is already running (run_44k.bat?); try again later")
        return 3
    if not acquire_lock():
        log.error("Another monthly update holds %s; delete it if that run is dead", LOCK)
        return 3

    try:
        today = date.today()
        start = today - timedelta(days=args.days)
        fmt = "%d/%m/%Y"
        log.info("Monthly update for %s .. %s", start.isoformat(), today.isoformat())

        # 1. metadata for the window (own folder, fresh each run)
        run([PY, "gazette_scraper.py", "--from-date", start.strftime(fmt), "--to-date", today.strftime(fmt),
             "--out", str(MONTHLY), "--metadata-only", "--no-excel", "--fresh", "--limit", "100000"])

        # 2. merge into the main index
        added = merge(DATA / "gazette_index.csv", MONTHLY / "gazette_index.csv")

        # 3. PDFs (only missing ones are fetched)
        run([PY, "gazette_scraper.py", "--pdf-only", "--out", str(DATA), "--no-excel",
             "--workers", str(args.workers)])

        # 4. rebuild + swap the live index (also picks up PDFs that failed last time)
        run([PY, str(ROOT / "refresh_index.py"), "--workers", str(args.workers)])

        # 5. R2
        if args.skip_r2:
            log.info("R2 upload skipped (--skip-r2)")
        elif not r2_store.configured():
            log.warning("R2 not configured (.env); PDFs stay local only")
        else:
            s3 = r2_store.client()
            bucket = r2_store.bucket_name()
            prune = os.environ.get("R2_PRUNE_LOCAL", "").strip() in ("1", "true", "yes")
            counts = r2_store.sync_pdfs(s3, bucket, DATA / "pdfs", prune_local=prune)
            r2_store.upload_index(s3, bucket, [
                DATA / "gazette_index.csv", ROOT / "portal" / "gazettes.db", ROOT / "portal" / "text.db",
            ])
            if counts["failed"]:
                log.error("%d PDF uploads failed; they will retry next run", counts["failed"])
                return 1

        log.info("Monthly update finished: %d new gazettes", added)
        return 0
    except Exception:
        log.exception("Monthly update failed")
        return 1
    finally:
        LOCK.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(main())
