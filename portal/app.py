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
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from portal import land_match as land_match_lib
from portal import rag as rag_lib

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
MATCH_TIERS = land_match_lib.TIER_ORDER
CORPUS = land_match_lib.GazetteCorpus(DB_PATH)
KIND_ORDER = {"land": 0, "mention": 1, "address": 2}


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
    taluka_gu: Optional[str] = Query(None, max_length=120, description="Gujarati taluka name"),
    district: Optional[str] = Query(None, max_length=120),
    district_gu: Optional[str] = Query(None, max_length=120, description="Gujarati district name"),
    numbers: Optional[str] = Query(None, max_length=400, description="comma-separated block/survey numbers"),
    limit: int = Query(25, ge=1, le=100),
    db: sqlite3.Connection = Depends(get_db),
):
    """Gazettes that mention a land record, strongest evidence first.

    Matching runs on a normalised copy of every gazette body (portal/land_match.py):
    Gujarati and Latin digits are the same, and the vowel signs that PDF
    extraction breaks off are repaired, so "22/૧", "૨૨/૧" and "22/1" all match.
    A village mention followed by another taluka/district label ("Ta. Talod",
    "જિ. નવસારી") is a same-named village elsewhere and is skipped.

    Tiers:
      survey   - a block/survey no. within a short distance of the village name,
                 in text that does not read as a personal address list
                 (the parent survey no., e.g. 497 for 497/2, counts at a shorter distance)
      document - village and number both in the gazette, but far apart
      village  - the village is mentioned (an English name alone needs the taluka too)
    Within a tier, gazettes whose text around the hit reads as a land notice
    (acquisition, survey schedule, hectares, TP scheme ...) rank above ones
    that read as a personal address list.
    """
    started = time.perf_counter()
    if not (village or village_gu):
        raise HTTPException(status_code=400, detail="village or village_gu is required")
    raw_numbers = split_list(numbers)
    needles = land_match_lib.build_needles(
        village, village_gu, taluka, raw_numbers,
        taluka_gu=taluka_gu, district=district, district_gu=district_gu,
    )

    matches: list[land_match_lib.DocMatch] = []
    norm_bodies: dict[int, str] = {}
    for doc_id, body in CORPUS.candidates(db, needles):
        m = land_match_lib.match_document(doc_id, body, needles)
        if m:
            matches.append(m)
            norm_bodies[doc_id] = body

    by_id = {}
    if matches:
        ids = [m.doc_id for m in matches]
        for chunk_start in range(0, len(ids), 500):
            chunk = ids[chunk_start:chunk_start + 500]
            marks = ",".join("?" * len(chunk))
            for row in db.execute(f"SELECT * FROM gazettes WHERE id IN ({marks})", chunk):
                by_id[row["id"]] = row

    highlight = list(needles.village_pats) + ([needles.english] if needles.english else [])
    for n in needles.numbers:
        highlight.append(n.full)
        if n.base is not None:
            highlight.append(n.base)

    tiers: dict[str, dict] = {}
    for tier in MATCH_TIERS:
        in_tier = [m for m in matches if m.tier == tier and m.doc_id in by_id]
        # Stable two-pass sort: newest first, then land notices above mentions
        # above address lists, exact numbers above parent numbers, by relevance.
        in_tier.sort(key=lambda m: by_id[m.doc_id]["published_date"] or "", reverse=True)
        in_tier.sort(key=lambda m: (KIND_ORDER[m.reading.kind], m.via_parent, -m.reading.relevance))
        items = []
        for m in in_tier[:limit]:
            row = by_id[m.doc_id]
            item = serialize(row)
            item["snippet"] = land_match_lib.snippet_from(row["body"] or "", norm_bodies.get(m.doc_id, ""), m.anchor, m.anchor_len, highlight) or None
            item.update({
                "tier": tier,
                "relevance": m.reading.relevance,
                "kind": m.reading.kind,
                "reasons": m.reading.reasons,
                "matched_numbers": m.matched_numbers,
                "via_parent": m.via_parent,
            })
            items.append(item)
        tiers[tier] = {
            "total": len(in_tier),
            "land": sum(1 for m in in_tier if m.reading.kind == "land"),
            "address": sum(1 for m in in_tier if m.reading.kind == "address"),
            "items": items,
        }

    response.headers["Cache-Control"] = "public, max-age=60"
    return {
        "village": village,
        "village_gu": village_gu,
        "taluka": taluka,
        "numbers": raw_numbers,
        "number_variants": {n.raw: n.variants for n in needles.numbers},
        "tiers": tiers,
        "total": sum(t["total"] for t in tiers.values()),
        "land_total": sum(t["land"] for t in tiers.values()),
        "address_total": sum(t["address"] for t in tiers.values()),
        "took_ms": round((time.perf_counter() - started) * 1000, 1),
    }



@app.get("/api/gazettes/{uid}/excerpt")
def gazette_excerpt(
    uid: str,
    village: Optional[str] = Query(None, max_length=120),
    village_gu: Optional[str] = Query(None, max_length=120),
    taluka: Optional[str] = Query(None, max_length=120),
    taluka_gu: Optional[str] = Query(None, max_length=120),
    district: Optional[str] = Query(None, max_length=120),
    district_gu: Optional[str] = Query(None, max_length=120),
    numbers: Optional[str] = Query(None, max_length=400),
    radius: int = Query(2500, ge=500, le=6000, description="chars of text kept on each side of the match"),
    db: sqlite3.Connection = Depends(get_db),
):
    """The part of one gazette that concerns one land record, for AI reading.

    Runs the same matcher as /api/land-match on this gazette only, so an
    excerpt exists only where the record really matched (404 "not_matched"
    otherwise), and cuts the original text around the strongest hit: the
    village/number of interest are wrapped in [[ ]]. Keeps the AI input small
    (a few thousand chars instead of a whole PDF) and on the right page.
    """
    if not (village or village_gu):
        raise HTTPException(status_code=400, detail="village or village_gu is required")
    row = db.execute("SELECT * FROM gazettes WHERE uid = ?", (uid,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Gazette not found")
    original = row["body"] or ""
    base = serialize(row)
    if not original.strip():
        # Scanned PDF without a text layer: nothing to read until OCR.
        return {**base, "text_available": False, "matched": False, "excerpt": None}

    norm_row = db.execute("SELECT body FROM gazettes_norm WHERE id = ?", (row["id"],)).fetchone()
    norm_body = norm_row["body"] if norm_row else land_match_lib.normalize(original)
    needles = land_match_lib.build_needles(
        village, village_gu, taluka, split_list(numbers),
        taluka_gu=taluka_gu, district=district, district_gu=district_gu,
    )
    m = land_match_lib.match_document(row["id"], norm_body, needles)
    if m is None:
        raise HTTPException(status_code=404, detail="not_matched")

    highlight = list(needles.village_pats) + ([needles.english] if needles.english else [])
    for n in needles.numbers:
        highlight.append(n.full)
        if n.base is not None:
            highlight.append(n.base)
    excerpt = land_match_lib.snippet_from(original, norm_body, m.anchor, m.anchor_len, highlight, radius=radius)
    return {
        **base,
        "text_available": True,
        "matched": True,
        "tier": m.tier,
        "kind": m.reading.kind,
        "relevance": m.reading.relevance,
        "reasons": m.reading.reasons,
        "matched_numbers": m.matched_numbers,
        "via_parent": m.via_parent,
        "body_chars": len(original),
        "excerpt": excerpt,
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


_R2 = None


def r2_pdf_link(name: str, download: bool) -> Optional[str]:
    """Presigned R2 link for a PDF whose local copy was pruned, or None (R2 not configured)."""
    global _R2
    import sys

    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))
    try:
        import r2_store
    except ImportError:
        return None
    if not r2_store.configured():
        return None
    if _R2 is None:
        _R2 = r2_store.client()
    return r2_store.presign_pdf(_R2, r2_store.bucket_name(), name, download)


@app.get("/pdfs/{filename}")
def serve_pdf(filename: str, download: bool = False):
    name = os.path.basename(filename.replace("\\", "/"))
    if name != filename or not PDF_NAME_RE.match(name):
        raise HTTPException(status_code=404, detail="PDF not found")
    path = PDF_DIR / name
    if not path.is_file():
        if PDF_BASE_URL:
            # Local copy pruned after upload to R2; send the client to the bucket.
            return RedirectResponse(f"{PDF_BASE_URL}/{quote(name)}", status_code=302)
        signed = r2_pdf_link(name, download)
        if signed:
            # Private bucket: a 10-minute presigned link (never cached).
            return RedirectResponse(signed, status_code=302, headers={"Cache-Control": "no-store"})
        raise HTTPException(status_code=404, detail="PDF not found")

    headers = {"Cache-Control": "public, max-age=86400"}
    if download:
        headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return FileResponse(path, media_type="application/pdf", headers=headers)


@app.get("/api/rag/search")
def rag_search(
    q: str = Query("", max_length=200, description="free-text query"),
    year: Optional[int] = Query(None, ge=1991, le=2100),
    gazette_type: Optional[str] = Query(None, alias="type"),
    part: Optional[str] = None,
    department: Optional[str] = None,
    uid: Optional[list[str]] = Query(None, description="scope to these gazette uids (already matched to a record)"),
    limit: int = Query(10, ge=1, le=50),
    db: sqlite3.Connection = Depends(get_db),
):
    """Hybrid retrieval for the RAG layer: metadata filter + BM25, RRF-fused.

    Returns citation-ready items (uid + snippet). The dense retriever joins the
    same fusion list once the vector index exists (docs/RAG_PRODUCTION_PLAN.md).
    """
    if not q.strip() and not any((year, gazette_type, part, department)):
        raise HTTPException(status_code=400, detail="q or at least one filter is required")
    hits = rag_lib.search(
        db, q, department=department, year=year, gazette_part=part, gazette_type=gazette_type, uids=uid, limit=limit
    )
    rows = {}
    if hits:
        placeholders = ",".join("?" for _ in hits)
        rows = {
            r["uid"]: r
            for r in db.execute(f"SELECT * FROM gazettes WHERE uid IN ({placeholders})", [h.uid for h in hits])
        }
    items = []
    for hit in hits:
        row = rows.get(hit.uid)
        if row is None:
            continue
        item = serialize(row)
        item["snippet"] = clean_snippet(hit.snippet) or item.get("snippet")
        item["score"] = round(hit.score, 6)
        item["citation"] = hit.uid  # becomes uid#page=N once chunk rows carry pages
        items.append(item)
    return {
        "query": q,
        "filters": {"year": year, "type": gazette_type, "part": part, "department": department},
        "total": len(items),
        "items": items,
    }


@app.get("/health")
def health(db: sqlite3.Connection = Depends(get_db)):
    return {"ok": True, "records": db.execute("SELECT COUNT(*) FROM gazettes").fetchone()[0]}


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse((BASE_DIR / "templates" / "index.html").read_text(encoding="utf-8"))
