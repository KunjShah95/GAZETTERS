#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Extract text from the downloaded gazette PDFs into portal/text.db.

This is the bridge between the scraper and content search / RAG.  It is
resumable: already-extracted documents are skipped, failed ones are retried.

Usage:
    py portal/extract_text.py
    py portal/extract_text.py --workers 6
    py portal/extract_text.py --limit 50 --force
"""

from __future__ import annotations

import argparse
import logging
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Optional

try:
    import pymupdf  # PyMuPDF >= 1.24
except ImportError:  # pragma: no cover
    import fitz as pymupdf  # type: ignore

try:
    from tqdm import tqdm
except ImportError:  # pragma: no cover
    def tqdm(iterable=None, **kwargs):  # type: ignore
        return iterable if iterable is not None else []

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
DEFAULT_SRC_DB = BASE_DIR / "gazettes.db"
DEFAULT_TEXT_DB = BASE_DIR / "text.db"
DEFAULT_PDF_DIR = ROOT_DIR / "data" / "pdfs"

log = logging.getLogger("extract_text")

SCHEMA = """
CREATE TABLE IF NOT EXISTS texts (
    uid          TEXT PRIMARY KEY,
    content      TEXT NOT NULL DEFAULT '',
    pages        INTEGER NOT NULL DEFAULT 0,
    chars        INTEGER NOT NULL DEFAULT 0,
    status       TEXT NOT NULL,          -- ok | empty | error
    error        TEXT NOT NULL DEFAULT '',
    extracted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_texts_status ON texts(status);
"""


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--src-db", default=str(DEFAULT_SRC_DB), help="portal SQLite DB with uid/pdf_file")
    parser.add_argument("--text-db", default=str(DEFAULT_TEXT_DB), help="output text database")
    parser.add_argument("--pdf-dir", default=str(DEFAULT_PDF_DIR))
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--limit", type=int, default=0, help="only process N documents (0 = all)")
    parser.add_argument("--force", action="store_true", help="re-extract even if cached")
    return parser.parse_args(argv)


def extract_pdf(path: Path) -> tuple[str, int]:
    doc = pymupdf.open(path)
    try:
        pages = [(page.get_text("text") or "") for page in doc]
    finally:
        doc.close()
    text = "\n".join(pages)
    text = re.sub(r"[\uFFFD\x00-\x08\x0b\x0c\x0e-\x1f]", " ", text).strip()
    return text, len(pages)


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")

    src_db = Path(args.src_db).expanduser().resolve()
    text_db = Path(args.text_db).expanduser().resolve()
    pdf_dir = Path(args.pdf_dir).expanduser().resolve()

    if not src_db.exists():
        log.error("Source database not found: %s (run portal/build_db.py first)", src_db)
        return 1

    src = sqlite3.connect(src_db)
    src.row_factory = sqlite3.Row
    rows = src.execute(
        "SELECT uid, pdf_file FROM gazettes WHERE has_pdf = 1 ORDER BY published_date DESC, id DESC"
    ).fetchall()
    src.close()
    log.info("%d PDF records in the index", len(rows))

    text_db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(text_db)
    conn.executescript(SCHEMA)

    done = set()
    if not args.force:
        done = {
            uid
            for uid, status in conn.execute("SELECT uid, status FROM texts")
            if status in ("ok", "empty")
        }

    todo = [row for row in rows if args.force or row["uid"] not in done]
    if args.limit:
        todo = todo[: args.limit]
    log.info("%d to extract, %d already cached", len(todo), len(rows) - len(todo))

    counts = {"ok": 0, "empty": 0, "error": 0}
    total_chars = 0
    started = time.perf_counter()

    def task(row: sqlite3.Row):
        uid = row["uid"]
        name = os.path.basename((row["pdf_file"] or "").replace("\\", "/"))
        if not name:
            return uid, "", 0, "error", "missing pdf_file"
        path = pdf_dir / name
        if not path.is_file():
            return uid, "", 0, "error", "file not found"
        try:
            text, pages = extract_pdf(path)
        except Exception as exc:  # noqa: BLE001 - one bad PDF must not stop the run
            return uid, "", 0, "error", f"{type(exc).__name__}: {exc}"[:500]
        status = "ok" if len(text) >= 20 else "empty"
        return uid, text, pages, status, ""

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = [pool.submit(task, row) for row in todo]
        for index, future in enumerate(tqdm(as_completed(futures), total=len(futures), desc="Extract", unit="pdf"), 1):
            uid, text, pages, status, error = future.result()
            conn.execute(
                """
                INSERT INTO texts (uid, content, pages, chars, status, error, extracted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    content=excluded.content, pages=excluded.pages, chars=excluded.chars,
                    status=excluded.status, error=excluded.error, extracted_at=excluded.extracted_at
                """,
                (
                    uid, text, pages, len(text), status, error,
                    datetime.now().isoformat(timespec="seconds"),
                ),
            )
            counts[status] = counts.get(status, 0) + 1
            total_chars += len(text)
            if index % 50 == 0:
                conn.commit()

    conn.commit()
    conn.execute("ANALYZE")
    conn.commit()
    conn.close()

    elapsed = time.perf_counter() - started
    log.info(
        "Extracted %d: %d ok, %d empty (no text layer), %d error in %.1fs",
        len(todo), counts["ok"], counts["empty"], counts["error"], elapsed,
    )
    log.info("Added %.1f MB of text; database: %.1f MB", total_chars / 1e6, text_db.stat().st_size / 1e6)
    if counts["error"]:
        log.warning("Re-run to retry failed PDFs (cached documents are skipped).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
