#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build the SQLite + FTS5 database used by the gazette search portal.

Usage (from the project root):
    py portal/build_db.py
    py portal/build_db.py --csv data/gazette_index.csv --db portal/gazettes.db
"""

from __future__ import annotations

import argparse
import csv
import logging
import os
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Dict, Optional

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CSV = ROOT / "data" / "gazette_index.csv"
DEFAULT_DB = Path(__file__).resolve().parent / "gazettes.db"
DEFAULT_TEXT_DB = Path(__file__).resolve().parent / "text.db"
DEFAULT_PDF_DIR = ROOT / "data" / "pdfs"

sys.path.insert(0, str(ROOT))
from portal.land_match import normalize  # noqa: E402  (same normal form the matcher uses)

log = logging.getLogger("build_db")

SCHEMA = """
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

DROP TABLE IF EXISTS norm_fts;
DROP TABLE IF EXISTS gazettes_norm;
DROP TABLE IF EXISTS gazettes_fts;
DROP TABLE IF EXISTS gazettes;
DROP TABLE IF EXISTS meta;

CREATE TABLE gazettes (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    uid            TEXT NOT NULL UNIQUE,   -- cdbid (falls back to docid)
    docid          TEXT NOT NULL,
    cdbid          TEXT,
    sr_no          INTEGER,
    issue_no       TEXT,
    gazette_type   TEXT,
    gazette_part   TEXT,
    published_date TEXT,                   -- ISO yyyy-mm-dd
    year           INTEGER,
    department     TEXT,
    press          TEXT,
    pdf_url        TEXT,                   -- original ViewPdf2 URL
    pdf_file       TEXT,                   -- basename under GAZETTE_PDF_DIR
    pdf_status     TEXT,
    file_size      INTEGER,
    has_pdf        INTEGER NOT NULL DEFAULT 0,
    body           TEXT NOT NULL DEFAULT ''   -- extracted PDF text (for search)
);

CREATE INDEX idx_gazettes_date  ON gazettes(published_date DESC, id DESC);
CREATE INDEX idx_gazettes_year  ON gazettes(year);
CREATE INDEX idx_gazettes_type  ON gazettes(gazette_type);
CREATE INDEX idx_gazettes_part  ON gazettes(gazette_part);
CREATE INDEX idx_gazettes_press ON gazettes(press);
CREATE INDEX idx_gazettes_dept  ON gazettes(department);
CREATE INDEX idx_gazettes_docid ON gazettes(docid);
CREATE INDEX idx_gazettes_pdf   ON gazettes(has_pdf, published_date DESC);

CREATE VIRTUAL TABLE gazettes_fts USING fts5(
    issue_no,
    docid,
    department,
    press,
    gazette_type,
    gazette_part,
    body,
    content = 'gazettes',
    content_rowid = 'id',
    tokenize = 'unicode61 remove_diacritics 2'
);

-- Land-record matching (portal/land_match.py): each body in the matcher's
-- normal form (digits unified, broken Gujarati signs repaired), with its own
-- FTS index to pick candidate gazettes. Keeps the matcher on disk, so memory
-- does not grow with the index (44k gazettes = ~300 MB of text).
CREATE TABLE gazettes_norm (
    id   INTEGER PRIMARY KEY,                -- = gazettes.id
    body TEXT NOT NULL
);

CREATE VIRTUAL TABLE norm_fts USING fts5(
    body,
    content = 'gazettes_norm',
    content_rowid = 'id',
    tokenize = 'unicode61 remove_diacritics 0'
);

CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--csv", default=str(DEFAULT_CSV), help="scraper CSV index")
    parser.add_argument("--db", default=str(DEFAULT_DB), help="output SQLite database")
    parser.add_argument("--pdf-dir", default=str(DEFAULT_PDF_DIR), help="folder containing PDFs")
    parser.add_argument("--text-db", default=str(DEFAULT_TEXT_DB), help="extracted text database")
    return parser.parse_args(argv)


def iso_date(row: Dict[str, str]) -> str:
    value = (row.get("date_iso") or "").strip()
    if value:
        return value
    raw = (row.get("date") or "").strip()
    try:
        return datetime.strptime(raw, "%d/%m/%Y").date().isoformat()
    except ValueError:
        return ""


def valid_pdf(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 512:
            return False
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def main(argv: Optional[list[str]] = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)-7s %(message)s")

    csv_path = Path(args.csv).expanduser().resolve()
    db_path = Path(args.db).expanduser().resolve()
    pdf_dir = Path(args.pdf_dir).expanduser().resolve()

    if not csv_path.exists():
        log.error("CSV not found: %s", csv_path)
        return 1
    if not pdf_dir.is_dir():
        log.warning("PDF directory not found: %s (records will have has_pdf=0)", pdf_dir)

    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    for suffix in ("-wal", "-shm"):
        extra = Path(str(db_path) + suffix)
        if extra.exists():
            extra.unlink()

    with csv_path.open("r", encoding="utf-8-sig", newline="") as fh:
        rows = list(csv.DictReader(fh))
    log.info("Read %d rows from %s", len(rows), csv_path)

    conn = sqlite3.connect(db_path)
    conn.executescript(SCHEMA)

    text_db = Path(args.text_db).expanduser().resolve()
    has_text = text_db.exists()
    if has_text:
        conn.execute("ATTACH DATABASE ? AS textdb", (str(text_db),))
        log.info("Attaching extracted text: %s", text_db)
    else:
        log.warning("Text database not found: %s (content search disabled)", text_db)

    inserted = 0
    duplicates = 0
    missing_pdf = 0
    seen: set[str] = set()

    for row in rows:
        docid = (row.get("docid") or "").strip()
        cdbid = (row.get("cdbid") or "").strip()
        uid = cdbid or docid
        if not uid:
            continue
        if uid in seen:
            duplicates += 1
            continue
        seen.add(uid)

        pdf_file = os.path.basename((row.get("pdf_file") or "").strip().replace("\\", "/"))
        path = pdf_dir / pdf_file if pdf_file else None
        has_pdf = bool(pdf_file and path and valid_pdf(path))
        if pdf_file and not has_pdf and (row.get("pdf_status") or "").strip() == "r2":
            # Local copy was pruned after upload; the PDF lives in the R2 bucket.
            has_pdf = True
        if pdf_file and not has_pdf:
            missing_pdf += 1

        size = 0
        if has_pdf and path:
            try:
                size = path.stat().st_size
            except OSError:
                size = 0
        if not size:
            try:
                size = int((row.get("file_size") or "0").strip() or 0)
            except ValueError:
                size = 0

        published = iso_date(row)
        year = int(published[:4]) if len(published) >= 4 and published[:4].isdigit() else None

        content = ""
        if has_text:
            text_row = conn.execute(
                "SELECT content FROM textdb.texts WHERE uid = ? AND status = 'ok'", (uid,)
            ).fetchone()
            if text_row:
                content = (text_row[0] or "").replace("\x00", " ")

        conn.execute(
            """
            INSERT INTO gazettes (
                uid, docid, cdbid, sr_no, issue_no, gazette_type, gazette_part,
                published_date, year, department, press, pdf_url, pdf_file,
                pdf_status, file_size, has_pdf, body
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                uid,
                docid,
                cdbid,
                int(row["sr_no"]) if (row.get("sr_no") or "").strip().isdigit() else None,
                (row.get("issue_no") or "").strip(),
                (row.get("gazette_type") or "").strip(),
                (row.get("gazette_part") or "").strip(),
                published,
                year,
                (row.get("department") or "").strip(),
                (row.get("press") or "").strip(),
                (row.get("pdf_url") or "").strip(),
                pdf_file if has_pdf else "",
                (row.get("pdf_status") or "").strip(),
                size,
                1 if has_pdf else 0,
                content,
            ),
        )
        if content:
            conn.execute(
                "INSERT INTO gazettes_norm(id, body) VALUES (last_insert_rowid(), ?)",
                (normalize(content),),
            )
        inserted += 1

    conn.execute("INSERT INTO gazettes_fts(gazettes_fts) VALUES('rebuild')")
    conn.execute("INSERT INTO norm_fts(norm_fts) VALUES('rebuild')")

    today = datetime.now().isoformat(timespec="seconds")
    meta = {
        "built_at": today,
        "source_csv": str(csv_path),
        "pdf_dir": str(pdf_dir),
        "records": str(inserted),
        "with_pdf": str(conn.execute("SELECT COUNT(*) FROM gazettes WHERE has_pdf=1").fetchone()[0]),
        "with_text": str(conn.execute("SELECT COUNT(*) FROM gazettes WHERE LENGTH(body)>0").fetchone()[0]),
    }
    conn.executemany("INSERT INTO meta(key, value) VALUES(?, ?)", meta.items())
    conn.commit()
    conn.execute("ANALYZE")
    conn.commit()

    total = conn.execute("SELECT COUNT(*) FROM gazettes").fetchone()[0]
    with_pdf = conn.execute("SELECT COUNT(*) FROM gazettes WHERE has_pdf=1").fetchone()[0]
    with_text = conn.execute("SELECT COUNT(*) FROM gazettes WHERE LENGTH(body)>0").fetchone()[0]
    years = conn.execute(
        "SELECT MIN(published_date), MAX(published_date) FROM gazettes"
    ).fetchone()
    conn.close()

    log.info(
        "Built %s: %d records, %d with PDF, %d with extracted text, %d missing PDF, %d duplicate uid",
        db_path, total, with_pdf, with_text, missing_pdf, duplicates,
    )
    log.info("Date range: %s .. %s", years[0], years[1])
    log.info("Database size: %.1f MB", db_path.stat().st_size / 1e6)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
