#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build a search index of the newest N gazettes WITH their text, then push it to R2.

Runs beside a long metadata scrape in data/ without touching it:
  1. snapshot the newest --rows rows of data/gazette_index.csv into <work>/
  2. hard-link PDFs already in data/pdfs (no re-download), fetch the rest
     (gazette_scraper.py --pdf-only, resumable)
  3. build the index, extract text (cached in portal/text.db), rebuild, swap live
  4. upload new PDFs + the index to R2 (the VPS pulls it with r2_store.py pull-index)

Usage: py build_subset.py --rows 10000            (re-run to resume)
Log:   <work>/build_subset.log
"""
from __future__ import annotations

import argparse
import csv
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PY = sys.executable


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=10000)
    ap.add_argument("--work", default="data_10k")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--skip-r2", action="store_true")
    args = ap.parse_args()

    work = (ROOT / args.work).resolve()
    (work / "pdfs").mkdir(parents=True, exist_ok=True)
    log_path = work / "build_subset.log"

    def log(msg: str) -> None:
        line = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}"
        print(line, flush=True)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    def run(*cmd: str) -> None:
        log("$ " + " ".join(cmd))
        with log_path.open("a", encoding="utf-8") as fh:
            rc = subprocess.call([PY, *cmd], cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT)
        if rc != 0:
            raise SystemExit(f"failed ({rc}): {' '.join(cmd)} — re-run to resume; live index unchanged")

    csv_path = work / "gazette_index.csv"
    if not csv_path.exists():
        with (ROOT / "data" / "gazette_index.csv").open(encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            fields, rows = reader.fieldnames, list(reader)
        rows.sort(key=lambda r: r.get("date_iso") or "", reverse=True)
        rows = rows[: args.rows]
        with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=fields)
            w.writeheader()
            w.writerows(rows)
        log(f"Snapshot: {len(rows)} newest gazettes ({rows[-1].get('date_iso')} .. {rows[0].get('date_iso')})")

    linked = 0
    for pdf in (ROOT / "data" / "pdfs").glob("*.pdf"):
        dest = work / "pdfs" / pdf.name
        if not dest.exists():
            try:
                os.link(pdf, dest)
            except OSError:
                continue
            linked += 1
    log(f"Linked {linked} PDFs already downloaded")

    run("gazette_scraper.py", "--pdf-only", "--out", str(work), "--no-excel",
        "--workers", str(args.workers), "--timeout", "90")

    new_db = ROOT / "portal" / "gazettes_new.db"
    build = ["portal/build_db.py", "--csv", str(csv_path), "--pdf-dir", str(work / "pdfs"), "--db", str(new_db)]
    run(*build)
    run("portal/extract_text.py", "--src-db", str(new_db), "--pdf-dir", str(work / "pdfs"), "--workers", str(args.workers))
    run(*build)
    run("portal/swap_db.py", str(new_db), str(ROOT / "portal" / "gazettes.db"))
    log("Index is live")

    if not args.skip_r2:
        sys.path.insert(0, str(ROOT))
        import logging
        import r2_store
        logging.basicConfig(level=logging.INFO, handlers=[logging.FileHandler(log_path, encoding="utf-8")])
        # csv_path: mark rows of THIS snapshot as in R2, never the CSV the main scrape is writing.
        counts = r2_store.sync_pdfs(r2_store.client(), r2_store.bucket_name(), work / "pdfs", 8, csv_path=csv_path)
        log(f"PDF sync: {counts}")
        r2_store.upload_index(r2_store.client(), r2_store.bucket_name(),
                              [csv_path, ROOT / "portal" / "gazettes.db", ROOT / "portal" / "text.db"])
        log("Uploaded PDFs + index to R2")
    log("DONE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
