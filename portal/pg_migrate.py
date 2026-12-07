#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Copy the SQLite gazette index into Postgres (schema: migrations/postgres/).

    py portal/pg_migrate.py --dry-run            # count only, no server needed
    py portal/pg_migrate.py                      # needs DATABASE_URL
    py portal/pg_migrate.py --dsn "postgresql://..." --batch 1000

Idempotent: rows are upserted on uid, so a re-run after a failed copy resumes
without duplicates. PDFs and the text cache are not copied here -- PDFs live in
R2, and `body` (the extracted text) is already a column of gazettes.
"""
from __future__ import annotations

import argparse
import os
import sqlite3
from pathlib import Path
from typing import Iterator, Sequence

HERE = Path(__file__).resolve().parent
DEFAULT_SQLITE = HERE / "gazettes.db"

COLUMNS = (
    "uid", "docid", "cdbid", "sr_no", "issue_no", "gazette_type", "gazette_part",
    "published_date", "year", "department", "press", "pdf_url", "pdf_file",
    "pdf_status", "file_size", "has_pdf", "body",
)

INSERT = (
    f"INSERT INTO gazettes ({', '.join(COLUMNS)}) VALUES ({', '.join(['%s'] * len(COLUMNS))}) "
    "ON CONFLICT (uid) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in COLUMNS if c != "uid")
)


def rows(sqlite_path: Path, batch: int, limit: int | None = None) -> Iterator[tuple]:
    conn = sqlite3.connect(f"file:{sqlite_path}?mode=ro", uri=True)
    try:
        sql = f"SELECT {', '.join(COLUMNS)} FROM gazettes ORDER BY id"
        if limit:
            sql += f" LIMIT {int(limit)}"
        cur = conn.execute(sql)
        while True:
            chunk = cur.fetchmany(batch)
            if not chunk:
                return
            for raw in chunk:
                row = dict(zip(COLUMNS, raw))
                row["has_pdf"] = bool(row["has_pdf"])
                row["published_date"] = row["published_date"] or None
                yield tuple(row[c] for c in COLUMNS)
    finally:
        conn.close()


def main(argv: Sequence[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--sqlite", default=str(DEFAULT_SQLITE))
    p.add_argument("--dsn", default=os.environ.get("DATABASE_URL", ""))
    p.add_argument("--batch", type=int, default=500)
    p.add_argument("--limit", type=int, help="copy at most N rows")
    p.add_argument("--dry-run", action="store_true", help="read SQLite and report, never connect")
    args = p.parse_args(argv)

    sqlite_path = Path(args.sqlite)
    if not sqlite_path.is_file():
        print(f"SQLite database not found: {sqlite_path}")
        return 2

    if args.dry_run:
        n = 0
        for _ in rows(sqlite_path, args.batch, args.limit):
            n += 1
        print(f"dry run: would upsert {n} gazettes from {sqlite_path}")
        return 0

    if not args.dsn:
        print("DATABASE_URL is not set (or pass --dsn)")
        return 2
    import psycopg

    copied = 0
    with psycopg.connect(args.dsn) as conn:
        with conn.cursor() as cur:
            batch = []
            for row in rows(sqlite_path, args.batch, args.limit):
                batch.append(row)
                if len(batch) >= args.batch:
                    cur.executemany(INSERT, batch)
                    copied += len(batch)
                    batch.clear()
            if batch:
                cur.executemany(INSERT, batch)
                copied += len(batch)
        conn.commit()
    print(f"upserted {copied} gazettes into Postgres")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
