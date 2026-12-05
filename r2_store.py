#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Cloudflare R2 storage for the gazette PDFs and index files.

R2 speaks the S3 API, so this uses boto3 against
``https://<account_id>.r2.cloudflarestorage.com``.

Configuration comes from the environment or a ``.env`` file in the project
root (it is git-ignored):

    R2_ACCOUNT_ID          Cloudflare account id
    R2_ACCESS_KEY_ID       R2 API token access key
    R2_SECRET_ACCESS_KEY   R2 API token secret
    R2_BUCKET              bucket name (default: gazattes)
    R2_PUBLIC_BASE_URL     optional public URL of the bucket (r2.dev or custom
                           domain); printed as the GAZETTE_PDF_BASE_URL to use

Bucket layout:

    pdfs/<file>.pdf                    every gazette PDF
    index/gazette_index.csv            latest metadata CSV
    index/gazettes.db, index/text.db   latest search index + extracted text
    index/history/<YYYY-MM-DD>/...     dated copy of the CSV for each run

Commands:

    py r2_store.py check               verify credentials and bucket access
    py r2_store.py create-bucket       create the bucket (token needs
                                       Admin Read & Write)
    py r2_store.py sync-pdfs           upload PDFs missing from the bucket
    py r2_store.py sync-pdfs --prune-local
                                       ...and delete local copies that are
                                       confirmed in the bucket with the same size
    py r2_store.py upload-index        upload CSV + databases
    py r2_store.py pull-index          download CSV + databases (VPS setup, or
                                       to take over a newer index built
                                       elsewhere); the live index is swapped
                                       in without stopping the portal
    py r2_store.py pull-index --if-changed
                                       ...only when the bucket copy changed

The portal (portal/app.py) serves a PDF whose local copy is gone through a
short-lived presigned R2 link, so the bucket can stay private.
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Dict, Iterable, Optional

ROOT = Path(__file__).resolve().parent
DEFAULT_BUCKET = "gazattes"
PDF_PREFIX = "pdfs/"
INDEX_PREFIX = "index/"

log = logging.getLogger("r2")


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

def load_dotenv(path: Path = ROOT / ".env") -> None:
    """Minimal .env reader (KEY=VALUE lines); existing env vars win."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.lower().startswith("export "):
            line = line[7:]
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def configured() -> bool:
    load_dotenv()
    return all(os.environ.get(k) for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"))


def bucket_name() -> str:
    load_dotenv()
    # R2 bucket names must be lowercase (3-63 chars, a-z 0-9 and hyphens).
    return (os.environ.get("R2_BUCKET") or os.environ.get("R2_BUCKET_NAME") or DEFAULT_BUCKET).strip().lower()


def client():
    load_dotenv()
    missing = [k for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY") if not os.environ.get(k)]
    if missing:
        raise SystemExit(f"R2 is not configured; set {', '.join(missing)} in .env")
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        raise SystemExit("boto3 is not installed: py -m pip install -r requirements.txt")
    return boto3.client(
        "s3",
        endpoint_url=f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
        aws_access_key_id=os.environ["R2_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["R2_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(retries={"max_attempts": 8, "mode": "adaptive"}, max_pool_connections=16),
    )


# --------------------------------------------------------------------------
# Operations
# --------------------------------------------------------------------------

def list_sizes(s3, bucket: str, prefix: str) -> Dict[str, int]:
    sizes: Dict[str, int] = {}
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        for obj in page.get("Contents", []):
            sizes[obj["Key"]] = obj["Size"]
    return sizes


def create_bucket(s3, bucket: str) -> None:
    from botocore.exceptions import ClientError

    try:
        s3.head_bucket(Bucket=bucket)
        log.info("Bucket %s already exists", bucket)
        return
    except ClientError as exc:
        code = str(exc.response.get("Error", {}).get("Code"))
        if code not in ("404", "NoSuchBucket", "NotFound", "403", "Forbidden"):
            raise
    try:
        s3.create_bucket(Bucket=bucket)
    except ClientError as exc:
        if str(exc.response.get("Error", {}).get("Code")) in ("AccessDenied", "403"):
            raise SystemExit(
                f"This R2 token cannot create or reach bucket '{bucket}'. Create it in the "
                "Cloudflare dashboard (R2 > Create bucket), or use a token with Admin Read & "
                f"Write, and give the token Object Read & Write on '{bucket}'."
            )
        raise
    log.info("Created bucket %s", bucket)


def check(s3, bucket: str) -> None:
    s3.head_bucket(Bucket=bucket)
    pdfs = list_sizes(s3, bucket, PDF_PREFIX)
    log.info("Bucket %s reachable: %d PDFs, %.1f MB", bucket, len(pdfs), sum(pdfs.values()) / 1e6)
    public = os.environ.get("R2_PUBLIC_BASE_URL", "").rstrip("/")
    if public:
        log.info("Portal setting: GAZETTE_PDF_BASE_URL=%s/%s", public, PDF_PREFIX.rstrip("/"))


def _upload(s3, bucket: str, path: Path, key: str, content_type: str) -> None:
    s3.upload_file(
        str(path), bucket, key,
        ExtraArgs={"ContentType": content_type, "CacheControl": "public, max-age=31536000, immutable"
                   if content_type == "application/pdf" else "no-cache"},
    )


def mark_in_r2(csv_path: Path, remote: Dict[str, int]) -> int:
    """Set pdf_status=r2 on CSV rows whose PDF is in the bucket.

    build_db.py then keeps has_pdf=1 and the scraper skips the download even
    though the local file is gone.
    """
    sys.path.insert(0, str(ROOT))
    from gazette_scraper import load_rows, save_rows

    rows = load_rows(csv_path)
    marked = 0
    for row in rows:
        name = os.path.basename((row.get("pdf_file") or "").replace("\\", "/"))
        if name and PDF_PREFIX + name in remote and row.get("pdf_status") != "r2":
            row["pdf_status"] = "r2"
            marked += 1
    if marked:
        save_rows(csv_path, rows)
    log.info("Marked %d CSV rows as stored in R2", marked)
    return marked


def sync_pdfs(s3, bucket: str, pdf_dir: Path, workers: int = 8, prune_local: bool = False,
              csv_path: Path = ROOT / "data" / "gazette_index.csv") -> Dict[str, int]:
    """Upload local PDFs that are missing (or a different size) in the bucket."""
    remote = list_sizes(s3, bucket, PDF_PREFIX)
    local = sorted(p for p in pdf_dir.glob("*.pdf") if p.is_file())
    todo = [p for p in local if remote.get(PDF_PREFIX + p.name) != p.stat().st_size]
    counts = {"local": len(local), "remote_before": len(remote), "uploaded": 0, "failed": 0, "pruned": 0}
    log.info("PDF sync: %d local, %d in bucket, %d to upload", len(local), len(remote), len(todo))

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = {pool.submit(_upload, s3, bucket, p, PDF_PREFIX + p.name, "application/pdf"): p for p in todo}
        for n, fut in enumerate(as_completed(futures), 1):
            p = futures[fut]
            try:
                fut.result()
                remote[PDF_PREFIX + p.name] = p.stat().st_size
                counts["uploaded"] += 1
            except Exception as exc:  # keep going; the next run retries
                counts["failed"] += 1
                log.warning("Upload failed for %s: %s", p.name, exc)
            if n % 200 == 0:
                log.info("  %d/%d uploaded", n, len(todo))

    if prune_local:
        mark_in_r2(csv_path, remote)  # record first, so a crash never loses track
        for p in local:
            if remote.get(PDF_PREFIX + p.name) == p.stat().st_size:
                p.unlink()
                counts["pruned"] += 1
        log.info("Pruned %d local PDFs that are safely in R2", counts["pruned"])

    log.info("PDF sync done: %s", counts)
    return counts


def upload_index(s3, bucket: str, files: Iterable[Path]) -> None:
    stamp = date.today().isoformat()
    for path in files:
        if not path.is_file():
            log.warning("Skip missing %s", path)
            continue
        ctype = "text/csv" if path.suffix == ".csv" else "application/octet-stream"
        _upload(s3, bucket, path, INDEX_PREFIX + path.name, ctype)
        if path.suffix == ".csv":
            _upload(s3, bucket, path, f"{INDEX_PREFIX}history/{stamp}/{path.name}", ctype)
        log.info("Uploaded %s (%.1f MB)", path.name, path.stat().st_size / 1e6)


INDEX_FILES = {
    # bucket key                        -> local path (gazettes.db lands beside the live one, then swaps)
    INDEX_PREFIX + "gazette_index.csv": ROOT / "data" / "gazette_index.csv",
    INDEX_PREFIX + "text.db": ROOT / "portal" / "text.db",
    INDEX_PREFIX + "gazettes.db": ROOT / "portal" / "gazettes_new.db",
}
PULL_MARKER = ROOT / "data" / ".r2_index_etags.json"


def pull_index(s3, bucket: str, if_changed: bool = False) -> bool:
    """Download CSV + text.db + gazettes.db from the bucket and swap the index live.

    Returns True when something was pulled. Each file is fetched to a temp
    name and renamed, so a failed download never leaves a half-written file.
    """
    import json

    remote = {}
    for key in INDEX_FILES:
        try:
            head = s3.head_object(Bucket=bucket, Key=key)
        except Exception as exc:  # botocore ClientError (404) or network
            raise SystemExit(f"{key} is not in bucket {bucket}: {exc}")
        remote[key] = head["ETag"].strip('"')

    seen = {}
    if PULL_MARKER.is_file():
        try:
            seen = json.loads(PULL_MARKER.read_text(encoding="utf-8"))
        except ValueError:
            seen = {}
    if if_changed and seen == remote:
        log.info("Bucket index unchanged since the last pull; nothing to do")
        return False

    for key, dest in INDEX_FILES.items():
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        log.info("Downloading %s -> %s", key, dest)
        s3.download_file(bucket, key, str(tmp))
        os.replace(tmp, dest)

    sys.path.insert(0, str(ROOT / "portal"))
    import swap_db
    if swap_db.main(["swap_db", str(ROOT / "portal" / "gazettes_new.db"), str(ROOT / "portal" / "gazettes.db")]) != 0:
        raise SystemExit("Pulled the index but could not swap it live (see above)")
    PULL_MARKER.write_text(json.dumps(remote, indent=2), encoding="utf-8")
    log.info("Pulled the index from R2 and put it live")
    return True


def presign_pdf(s3, bucket: str, name: str, download: bool = False, expires: int = 600) -> str:
    """A short-lived GET link for pdfs/<name> (works on a private bucket)."""
    params = {"Bucket": bucket, "Key": PDF_PREFIX + name, "ResponseContentType": "application/pdf"}
    if download:
        params["ResponseContentDisposition"] = f'attachment; filename="{name}"'
    return s3.generate_presigned_url("get_object", Params=params, ExpiresIn=expires)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: Optional[list] = None) -> int:
    p = argparse.ArgumentParser(description="Cloudflare R2 storage for gazettes")
    p.add_argument("command", choices=["check", "create-bucket", "sync-pdfs", "upload-index", "pull-index"])
    p.add_argument("--pdf-dir", default=str(ROOT / "data" / "pdfs"))
    p.add_argument("--workers", type=int, default=8)
    p.add_argument("--prune-local", action="store_true",
                   help="after sync, delete local PDFs that are in R2 with the same size")
    p.add_argument("--if-changed", action="store_true", help="pull-index: skip when the bucket copy is unchanged")
    args = p.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    s3 = client()
    bucket = bucket_name()

    if args.command == "check":
        check(s3, bucket)
    elif args.command == "create-bucket":
        create_bucket(s3, bucket)
    elif args.command == "sync-pdfs":
        counts = sync_pdfs(s3, bucket, Path(args.pdf_dir), args.workers, args.prune_local)
        return 1 if counts["failed"] else 0
    elif args.command == "upload-index":
        upload_index(s3, bucket, [
            ROOT / "data" / "gazette_index.csv",
            ROOT / "portal" / "gazettes.db",
            ROOT / "portal" / "text.db",
        ])
    elif args.command == "pull-index":
        pull_index(s3, bucket, args.if_changed)
    return 0


if __name__ == "__main__":
    sys.exit(main())
