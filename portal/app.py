#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""FastAPI search portal for the Gujarat e-Gazette dataset.

Run from the project root:
    py -m uvicorn portal.app:app --reload --port 8000

Environment variables:
    GAZETTE_DB       path to the SQLite database (default: portal/gazettes.db)
    GAZETTE_PDF_DIR  folder containing the PDFs (default: data/pdfs)
    GAZETTE_PDF_BASE_URL  public CDN/bucket base for PDF links (optional)
    GAZETTE_API_KEY  if set, /api/* and /pdfs/* require header X-API-Key with
                     this value (used when LRMS calls this service over a
                     public URL). The bundled search UI does not send it, so
                     leave it unset for local browsing.
"""

from __future__ import annotations

import hmac
import os
import re
import sqlite3
import time
from datetime import date
from pathlib import Path
from typing import Literal, Optional
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent
ROOT_DIR = BASE_DIR.parent
DB_PATH = Path(os.environ.get("GAZETTE_DB", BASE_DIR / "gazettes.db")).expanduser().resolve()
PDF_DIR = Path(os.environ.get("GAZETTE_PDF_DIR", ROOT_DIR / "data" / "pdfs")).expanduser().resolve()
PDF_BASE_URL = os.environ.get("GAZETTE_PDF_BASE_URL", "").rstrip("/")
API_KEY = os.environ.get("GAZETTE_API_KEY", "").strip()

if not DB_PATH.exists():
    raise RuntimeError(
        f"Gazette database not found at {DB_PATH}. "
        "Build it first with: py portal/build_db.py"
    )

app = FastAPI(
    title="Gujarat Gazette Search",
    description="Search the public Gujarat Government Gazette index.",
    version="1.0.0",
)
app.mount("/static", StaticFiles(directory=BASE_DIR / "static"), name="static")


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """Optional shared-key guard for machine clients such as LRMS."""
    if API_KEY and request.url.path.startswith(("/api/", "/pdfs/")):
        supplied = request.headers.get("x-api-key", "")
        if not hmac.compare_digest(supplied.encode(), API_KEY.encode()):
            return JSONResponse({"detail": "Invalid or missing API key"}, status_code=401)
    return await call_next(request)

PDF_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.pdf$")
FTS_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------

def get_db():
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = ON")
    try:
        yield conn
    finally:
        conn.close()


def fts_query(text: str) -> str:
    """Turn a user query into a safe FTS5 prefix query."""
    tokens = [t for t in FTS_TOKEN_RE.findall(text or "") if len(t) > 1][:12]
    return " AND ".join(f"{token}*" for token in tokens)


def parse_iso(value: Optional[str], label: str) -> Optional[str]:
    if not value:
        return None
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise HTTPException(status_code=400, detail=f"{label} must be YYYY-MM-DD")


def pdf_name(row: sqlite3.Row) -> str:
    return os.path.basename((row["pdf_file"] or "").replace("\\", "/"))


def clean_snippet(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    # PDF extraction can leave replacement/control characters; drop them.
    text = re.sub(r"[\uFFFD\x00-\x08\x0b\x0c\x0e-\x1f]", " ", value)
    text = re.sub(r"\s+", " ", text).strip()
    return text or None


def serialize(row: sqlite3.Row) -> dict:
    name = pdf_name(row)
    has_pdf = bool(row["has_pdf"]) and bool(name)
    keys = row.keys()
    if has_pdf and PDF_BASE_URL:
        # e.g. Cloudflare R2 / S3 public bucket or CDN path.
        pdf_url = f"{PDF_BASE_URL}/{quote(name)}"
        download_url = pdf_url
    elif has_pdf:
        pdf_url = f"/pdfs/{quote(name)}"
        download_url = f"/pdfs/{quote(name)}?download=1"
    else:
        pdf_url = None
        download_url = None
    return {
        "uid": row["uid"],
        "docid": row["docid"],
        "issue_no": row["issue_no"],
        "type": row["gazette_type"],
        "part": row["gazette_part"],
        "date": row["published_date"],
        "year": row["year"],
        "department": row["department"],
        "press": row["press"],
        "has_pdf": has_pdf,
        "pdf_url": pdf_url,
        "download_url": download_url,
        "source_url": row["pdf_url"],
        "file_size": row["file_size"] or 0,
        "snippet": clean_snippet(row["snippet"]) if "snippet" in keys else None,
    }


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------

@app.get("/api/gazettes")
def list_gazettes(
    response: Response,
    q: Optional[str] = Query(None, max_length=200, description="free-text search"),
    year: Optional[int] = Query(None, ge=1991, le=2100),
    gazette_type: Optional[str] = Query(None, alias="type"),
    part: Optional[str] = None,
    press: Optional[str] = None,
    department: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    has_pdf: Optional[bool] = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    sort: Literal["date_desc", "date_asc", "relevance"] = "date_desc",
    db: sqlite3.Connection = Depends(get_db),
):
    started = time.perf_counter()
    date_from = parse_iso(date_from, "date_from")
    date_to = parse_iso(date_to, "date_to")
    match = fts_query(q) if q else ""

    where: list[str] = []
    params: dict = {}

    if match:
        base = "FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id"
        where.append("gazettes_fts MATCH :match")
        params["match"] = match
    else:
        base = "FROM gazettes g"

    if year is not None:
        where.append("g.year = :year")
        params["year"] = year
    if gazette_type:
        where.append("g.gazette_type = :gazette_type")
        params["gazette_type"] = gazette_type
    if part:
        where.append("g.gazette_part = :part")
        params["part"] = part
    if press:
        where.append("g.press = :press")
        params["press"] = press
    if department:
        where.append("g.department = :department")
        params["department"] = department
    if date_from:
        where.append("g.published_date >= :date_from")
        params["date_from"] = date_from
    if date_to:
        where.append("g.published_date <= :date_to")
        params["date_to"] = date_to
    if has_pdf is not None:
        where.append("g.has_pdf = :has_pdf")
        params["has_pdf"] = 1 if has_pdf else 0

    where_sql = (" WHERE " + " AND ".join(where)) if where else ""

    total = db.execute(f"SELECT COUNT(*) {base}{where_sql}", params).fetchone()[0]

    if sort == "relevance" and match:
        # Column weights: issue, docid, department, press, type, part, content.
        order_sql = (
            "ORDER BY bm25(gazettes_fts, 12.0, 8.0, 6.0, 4.0, 3.0, 3.0, 1.0), "
            "g.published_date DESC, g.id DESC"
        )
    elif sort == "date_asc":
        order_sql = "ORDER BY g.published_date ASC, g.id ASC"
    else:
        order_sql = "ORDER BY g.published_date DESC, g.id DESC"

    # Column 6 is the extracted PDF text; a snippet is returned only when the
    # query actually matched inside the document.
    snippet_sql = (
        ", snippet(gazettes_fts, 6, '[[', ']]', '…', 42) AS snippet"
        if match else ", '' AS snippet"
    )
    rows = db.execute(
        f"SELECT g.*{snippet_sql} {base}{where_sql} {order_sql} LIMIT :limit OFFSET :offset",
        {**params, "limit": page_size, "offset": (page - 1) * page_size},
    ).fetchall()

    items = [serialize(row) for row in rows]
    took_ms = round((time.perf_counter() - started) * 1000, 1)
    response.headers["Cache-Control"] = "public, max-age=30"
    response.headers["X-Query-Time-Ms"] = str(took_ms)

    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size if total else 0,
        "sort": sort,
        "took_ms": took_ms,
    }


# --------------------------------------------------------------------------
# Land-record matching (used by LRMS Land Master)
# --------------------------------------------------------------------------

GU_DIGITS = str.maketrans("0123456789", "૦૧૨૩૪૫૬૭૮૯")
NEAR_WINDOW = 30  # tokens; acquisition tables put "Village: X" ~10-25 tokens above the rows
MATCH_TIERS = ("survey", "document", "village")


def fts_phrase(text: str) -> Optional[str]:
    """A quoted FTS5 phrase from free text (tokens only, so it is injection-safe)."""
    tokens = FTS_TOKEN_RE.findall(text or "")
    return '"' + " ".join(tokens) + '"' if tokens else None


def split_list(value: Optional[str], limit: int = 10) -> list[str]:
    seen: list[str] = []
    for part in (value or "").split(","):
        part = part.strip()
        if part and part not in seen:
            seen.append(part)
    return seen[:limit]


@app.get("/api/land-match")
def land_match(
    response: Response,
    village: Optional[str] = Query(None, max_length=120, description="English village name"),
    village_gu: Optional[str] = Query(None, max_length=120, description="Gujarati village name"),
    taluka: Optional[str] = Query(None, max_length=120),
    numbers: Optional[str] = Query(None, max_length=400, description="comma-separated block/survey numbers"),
    limit: int = Query(25, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
):
    """Gazettes that mention a land record, strongest evidence first.

    Tiers:
      survey   - the village name within NEAR_WINDOW tokens of a block/survey no.
      document - village and number both in the document, but far apart
      village  - the village is mentioned (English name needs the taluka too,
                 since short English names also occur in personal addresses)
    Numbers are tried in Latin and Gujarati digits, the village in both scripts.
    """
    started = time.perf_counter()
    villages = [p for p in (fts_phrase(village), fts_phrase(village_gu)) if p]
    if not villages:
        raise HTTPException(status_code=400, detail="village or village_gu is required")

    nums: list[str] = []
    for n in split_list(numbers):
        for variant in (n, n.translate(GU_DIGITS)):
            phrase = fts_phrase(variant)
            if phrase and phrase not in nums:
                nums.append(phrase)

    queries: dict[str, Optional[str]] = {"survey": None, "document": None, "village": None}
    if nums:
        queries["survey"] = " OR ".join(
            f"NEAR({v} {n}, {NEAR_WINDOW})" for v in villages for n in nums
        )
        queries["document"] = "({}) AND ({})".format(" OR ".join(villages), " OR ".join(nums))
    village_terms = []
    en, gu, tal = fts_phrase(village), fts_phrase(village_gu), fts_phrase(taluka)
    if en:
        village_terms.append(f"({en} AND {tal})" if tal else en)
    if gu:
        village_terms.append(gu)
    queries["village"] = " OR ".join(village_terms)

    seen: set[int] = set()
    tiers: dict[str, dict] = {}
    for tier in MATCH_TIERS:
        match = queries[tier]
        if not match:
            tiers[tier] = {"total": 0, "items": []}
            continue
        exclude = ""
        params: dict = {"match": match, "limit": limit}
        if seen:
            exclude = f" AND g.id NOT IN ({','.join(str(i) for i in seen)})"
        total = db.execute(
            f"SELECT COUNT(*) FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id "
            f"WHERE gazettes_fts MATCH :match{exclude}",
            params,
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT g.*, snippet(gazettes_fts, 6, '[[', ']]', '…', 42) AS snippet "
            f"FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id "
            f"WHERE gazettes_fts MATCH :match{exclude} "
            f"ORDER BY g.published_date DESC, g.id DESC LIMIT :limit",
            params,
        ).fetchall()
        # The dedup set must cover every hit in this tier, not only the page shown.
        seen.update(
            r[0] for r in db.execute(
                f"SELECT g.id FROM gazettes g JOIN gazettes_fts f ON f.rowid = g.id "
                f"WHERE gazettes_fts MATCH :match{exclude}",
                {"match": match},
            ).fetchall()
        )
        tiers[tier] = {"total": total, "items": [{**serialize(r), "tier": tier} for r in rows]}

    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "village": village,
        "village_gu": village_gu,
        "taluka": taluka,
        "numbers": split_list(numbers),
        "tiers": tiers,
        "total": sum(t["total"] for t in tiers.values()),
        "took_ms": round((time.perf_counter() - started) * 1000, 1),
    }


@app.get("/api/meta")
def meta(response: Response, db: sqlite3.Connection = Depends(get_db)):
    def facet(column: str, order: str = "count") -> list[dict]:
        order_sql = "count DESC, value COLLATE NOCASE" if order == "count" else "value COLLATE NOCASE"
        rows = db.execute(
            f"""
            SELECT {column} AS value, COUNT(*) AS count
            FROM gazettes
            WHERE {column} IS NOT NULL AND TRIM({column}) <> ''
            GROUP BY {column}
            ORDER BY {order_sql}
            """
        ).fetchall()
        return [{"value": r["value"], "count": r["count"]} for r in rows]

    totals = db.execute(
        """
        SELECT COUNT(*) AS total,
               COALESCE(SUM(has_pdf), 0) AS with_pdf,
               COALESCE(SUM(CASE WHEN LENGTH(body) > 0 THEN 1 ELSE 0 END), 0) AS with_text,
               MIN(published_date) AS date_min,
               MAX(published_date) AS date_max
        FROM gazettes
        """
    ).fetchone()
    built = db.execute("SELECT value FROM meta WHERE key = 'built_at'").fetchone()

    years = [
        {"year": r["year"], "count": r["count"]}
        for r in db.execute(
            """
            SELECT year, COUNT(*) AS count
            FROM gazettes WHERE year IS NOT NULL
            GROUP BY year ORDER BY year DESC
            """
        ).fetchall()
    ]

    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "total": totals["total"],
        "with_pdf": totals["with_pdf"],
        "with_text": totals["with_text"],
        "date_min": totals["date_min"],
        "date_max": totals["date_max"],
        "years": years,
        "types": facet("gazette_type"),
        "parts": facet("gazette_part", order="value"),
        "presses": facet("press", order="value"),
        "departments": facet("department", order="value"),
        "built_at": built["value"] if built else None,
    }


@app.get("/api/gazettes/{uid}")
def get_gazette(uid: str, db: sqlite3.Connection = Depends(get_db)):
    row = db.execute("SELECT * FROM gazettes WHERE uid = ?", (uid,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Gazette not found")
    return serialize(row)


@app.get("/pdfs/{filename}")
def serve_pdf(filename: str, download: bool = False):
    name = os.path.basename(filename.replace("\\", "/"))
    if name != filename or not PDF_NAME_RE.match(name):
        raise HTTPException(status_code=404, detail="PDF not found")
    path = PDF_DIR / name
    if not path.is_file():
        raise HTTPException(status_code=404, detail="PDF not found")

    headers = {"Cache-Control": "public, max-age=86400"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return FileResponse(path, media_type="application/pdf", headers=headers)


@app.get("/health")
def health(db: sqlite3.Connection = Depends(get_db)):
    return {"ok": True, "records": db.execute("SELECT COUNT(*) FROM gazettes").fetchone()[0]}


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse((BASE_DIR / "templates" / "index.html").read_text(encoding="utf-8"))
