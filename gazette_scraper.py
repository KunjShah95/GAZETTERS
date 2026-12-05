#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Gujarat e-Gazette scraper
=========================

Scrapes the public search page at
https://egazette.gujarat.gov.in/GazettesSearch.aspx

The site is an ASP.NET WebForms application, so every search / page change is a
POST that must carry the current ``__VIEWSTATE``.  This module replays those
postbacks with :mod:`requests`, parses the result grid, stores a CSV/Excel index
and downloads the linked gazette PDFs.

Typical use
-----------
    py gazette_scraper.py --limit 2000

By default it walks backwards from the current year (newest records first),
stops after ``--limit`` rows (the final page may add up to 9 extra rows) and
downloads every PDF into ``data/pdfs``.

Re-running the same command resumes: metadata pages are skipped using
``state.json`` and already-downloaded PDFs are detected by their file header.
Use ``--fresh`` to archive the old output and start over.

Only publicly available gazette records are accessed.  Please keep the default
delays, or raise them, so the site is not hammered.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import logging
import os
import random
import re
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urljoin, urlparse

import requests
import socket
import urllib3.util.connection as _urllib3_conn
from bs4 import BeautifulSoup

# The site publishes an IPv6 address that hangs on some networks; requests
# tries it first and burns the whole timeout before falling back. Use IPv4.
_urllib3_conn.allowed_gai_family = lambda: socket.AF_INET

try:
    from tqdm import tqdm
except ImportError:  # pragma: no cover - tqdm is listed in requirements.txt
    def tqdm(iterable=None, **kwargs):  # type: ignore
        return iterable if iterable is not None else []


# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------

BASE_URL = "https://egazette.gujarat.gov.in/GazettesSearch.aspx"
GRID_ID = "ContentPlaceHolder1_gvDocumentList"
PAGER_TARGET = "ctl00$ContentPlaceHolder1$gvDocumentList"
PAGE_SIZE = 10  # data rows per grid page (pager rows are also <tr> elements)

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)

MIN_YEAR = 1991
MAX_YEAR = 2100

CSV_FIELDS = [
    "sr_no",
    "issue_no",
    "gazette_type",
    "gazette_part",
    "date",
    "date_iso",
    "department",
    "press",
    "docid",
    "cdbid",
    "pdf_url",
    "pdf_file",
    "pdf_status",
    "file_size",
    "downloaded_at",
    "error",
]

log = logging.getLogger("gazette")


# --------------------------------------------------------------------------
# Errors / helpers
# --------------------------------------------------------------------------

class FatalError(RuntimeError):
    """Unrecoverable scraping error."""


def setup_logging(out_dir: Path, verbose: bool = False) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    log.handlers.clear()
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%H:%M:%S")
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    log.addHandler(console)
    fh = logging.FileHandler(out_dir / "scraper.log", encoding="utf-8", delay=True)
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(fmt)
    log.addHandler(fh)


def parse_ddmmyyyy(text: str) -> date:
    return datetime.strptime(text.strip(), "%d/%m/%Y").date()


def fmt_ddmmyyyy(value: date) -> str:
    return value.strftime("%d/%m/%Y")


def iso_date(text: str) -> str:
    try:
        return datetime.strptime(text.strip(), "%d/%m/%Y").date().isoformat()
    except (ValueError, AttributeError):
        return ""


def normalize_part(value: str) -> str:
    """Normalise 'Part I-B  Extra Gandhinagar' style labels for comparison."""
    text = re.sub(r"\s+", " ", (value or "")).strip().lower()
    for city in ("gandhinagar", "rajkot", "vadodara"):
        text = text.replace(city, "")
    return re.sub(r"\s+", " ", text).strip(" -")


def safe_pdf_name(docid: str, cdbid: str = "") -> str:
    """Collision-free PDF filename.

    The site occasionally reuses a docid for two different documents (different
    cdbid).  Appending the cdbid keeps both files; a truncated suffix is not
    enough because such pairs can share a long prefix.  With no cdbid the old
    docid-only name is returned, which lets existing downloads be reused.
    """
    raw = os.path.basename((docid or "").strip())
    stem = os.path.splitext(raw)[0]
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", stem)
    if not stem:
        stem = "gazette_" + hashlib.sha1((docid or "x").encode()).hexdigest()[:12]
    if cdbid:
        suffix = re.sub(r"[^A-Za-z0-9]", "", cdbid)
        if suffix:
            stem = f"{stem}__{suffix}"
    return f"{stem}.pdf"


def legacy_pdf_name(docid: str) -> str:
    return safe_pdf_name(docid, "")


def is_valid_pdf(path: Path) -> bool:
    try:
        if not path.is_file() or path.stat().st_size < 512:
            return False
        with path.open("rb") as fh:
            return fh.read(5) == b"%PDF-"
    except OSError:
        return False


def save_rows(path: Path, rows: List[Dict[str, str]]) -> None:
    """Atomically rewrite the CSV (also keeps a UTF-8 BOM for Excel)."""
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    os.replace(tmp, path)


def load_rows(path: Path) -> List[Dict[str, str]]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return [dict(r) for r in csv.DictReader(fh)]


def save_json(path: Path, obj: Dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def load_json(path: Path) -> Optional[Dict[str, Any]]:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read %s: %s", path, exc)
        return None


def new_segment(year: int, from_date: str = "", to_date: str = "") -> Dict[str, Any]:
    return {
        "year": year,
        "year_value": year - 1900,
        "from": from_date,
        "to": to_date,
        "next_page": 1,
        "done": False,
        "records": 0,
    }


# --------------------------------------------------------------------------
# Filters
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Filters:
    press: str = "0"          # 0 all, 1 Gandhinagar, 2 Rajkot, 3 Vadodara
    gazette_type: str = "1"   # 1 any, 2 Ordinary, 3 Extraordinary
    part: str = "0"           # 0 all, 1..31
    department: str = "0"     # 0 all, see site dropdown
    issue_no: str = ""
    extra_no: str = ""

    def form_fields(self, year_value: int, from_date: str, to_date: str) -> Dict[str, str]:
        return {
            "ctl00$ContentPlaceHolder1$cmbPressLocation": self.press,
            "ctl00$ContentPlaceHolder1$cmbGazetteType": self.gazette_type,
            "ctl00$ContentPlaceHolder1$drpSeriesNo": self.part,
            "ctl00$ContentPlaceHolder1$txtGazetteNo": self.issue_no,
            "ctl00$ContentPlaceHolder1$cmbYear": str(year_value),
            "ctl00$ContentPlaceHolder1$txtFromDate": from_date,
            "ctl00$ContentPlaceHolder1$txtToDate": to_date,
            "ctl00$ContentPlaceHolder1$drpDepartment": self.department,
            "ctl00$ContentPlaceHolder1$txtGazetteNoExtra": self.extra_no,
        }


# --------------------------------------------------------------------------
# HTTP client for the ASP.NET page
# --------------------------------------------------------------------------

class GazetteClient:
    """Small stateful client that keeps the ASP.NET ViewState alive."""

    def __init__(
        self,
        timeout: float = 60.0,
        retries: int = 5,
        delay: float = 0.75,
    ) -> None:
        self.timeout = timeout
        self.retries = max(1, retries)
        self.delay = max(0.0, delay)
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )
        self._hidden: Dict[str, str] = {}
        self._form: Dict[str, str] = {}
        self.soup: Optional[BeautifulSoup] = None

    # -- low level ---------------------------------------------------------

    def _request(self, method: str, url: str, **kwargs: Any) -> requests.Response:
        last_exc: Optional[Exception] = None
        for attempt in range(1, self.retries + 1):
            try:
                resp = self.session.request(method, url, timeout=self.timeout, **kwargs)
                if resp.status_code in (408, 425, 429, 500, 502, 503, 504):
                    raise requests.HTTPError(
                        f"HTTP {resp.status_code}", response=resp
                    )
                resp.raise_for_status()
                return resp
            except (requests.RequestException, OSError) as exc:
                last_exc = exc
                if attempt >= self.retries:
                    break
                wait = min(45.0, (2 ** attempt) + random.random())
                log.warning(
                    "request failed (%d/%d) %s: %s -- retrying in %.1fs",
                    attempt, self.retries, method, exc, wait,
                )
                time.sleep(wait)
        raise FatalError(f"{method} {url} failed after {self.retries} attempts: {last_exc}")

    def _absorb(self, html: str) -> BeautifulSoup:
        soup = BeautifulSoup(html, "lxml")
        hidden: Dict[str, str] = {}
        for inp in soup.select('input[type="hidden"]'):
            name = inp.get("name")
            if name:
                hidden[name] = inp.get("value", "")
        if "__VIEWSTATE" not in hidden:
            text = soup.get_text(" ", strip=True)[:300]
            raise FatalError(f"Page did not contain __VIEWSTATE (server error?): {text}")
        self._hidden = hidden
        self.soup = soup
        return soup

    def part_label(self, value: str) -> str:
        """Return the Part dropdown label for ``value`` (e.g. '1' -> 'Part-I ...')."""
        if self.soup is None:
            return ""
        select = self.soup.find("select", id="drpSeriesNo")
        if select is None:
            return ""
        for option in select.find_all("option"):
            if (option.get("value") or "") == str(value):
                return option.get_text(" ", strip=True)
        return ""

    # -- public ------------------------------------------------------------

    def load(self) -> BeautifulSoup:
        resp = self._request("GET", BASE_URL)
        return self._absorb(resp.text)

    def search(self, filters: Filters, year_value: int, from_date: str = "", to_date: str = "") -> str:
        if not self._hidden:
            self.load()
        data: Dict[str, str] = dict(self._hidden)
        data.update(
            {
                "__EVENTTARGET": "",
                "__EVENTARGUMENT": "",
                "__LASTFOCUS": "",
                "ctl00$hdnLang": "",
            }
        )
        data.update(filters.form_fields(year_value, from_date, to_date))
        data.update(self._hidden)  # never overwrite fresh ViewState
        data["ctl00$ContentPlaceHolder1$Button1"] = "Search"
        resp = self._request("POST", BASE_URL, data=data)
        self._absorb(resp.text)
        self._form = dict(data)
        return resp.text

    def goto_page(self, page: int) -> str:
        if not self._form:
            raise FatalError("search() must be called before goto_page()")
        data: Dict[str, str] = dict(self._form)
        data.update(self._hidden)
        for key in list(data):
            if key.endswith("$Button1") or key.endswith("$btnClear"):
                data.pop(key, None)
        data["__EVENTTARGET"] = PAGER_TARGET
        data["__EVENTARGUMENT"] = f"Page${page}"
        resp = self._request("POST", BASE_URL, data=data)
        self._absorb(resp.text)
        return resp.text


# --------------------------------------------------------------------------
# Parsing
# --------------------------------------------------------------------------

def parse_result(html: str) -> Tuple[List[Dict[str, str]], BeautifulSoup]:
    """Return the data rows on a result page (pager rows are ignored)."""
    soup = BeautifulSoup(html, "lxml")
    table = soup.find("table", id=GRID_ID)
    rows: List[Dict[str, str]] = []
    if table is None:
        return rows, soup

    for tr in table.find_all("tr"):
        tds = tr.find_all("td", recursive=False)
        if len(tds) < 9:
            continue
        cells = [td.get_text(" ", strip=True) for td in tds]
        if not cells[0].isdigit():
            # pager / footer rows
            continue

        hidden: Dict[str, str] = {}
        for inp in tr.select('input[type="hidden"]'):
            name = inp.get("name", "")
            if name:
                hidden[name.rsplit("$", 1)[-1]] = inp.get("value", "")

        docid = hidden.get("hdndocid", "").strip()
        cdbid = hidden.get("hdncouchdocid", "").strip()

        href = ""
        anchor = tds[7].find("a", href=True) if len(tds) > 7 else None
        if anchor:
            href = urljoin(BASE_URL, anchor["href"])
        if not docid and href:
            query = parse_qs(urlparse(href).query)
            docid = (query.get("docid") or [""])[0]
            cdbid = cdbid or (query.get("cdbid") or [""])[0]
        if not href and docid and cdbid:
            # Fallback for rows whose download link could not be parsed.
            href = (
                f"{urljoin(BASE_URL, 'ViewPdf2.aspx')}"
                f"?docid={docid}&cdbid={cdbid}&contentType=application/pdf"
            )

        if not docid:
            continue

        rows.append(
            {
                "sr_no": cells[0],
                "issue_no": cells[1],
                "gazette_type": cells[2],
                "gazette_part": cells[3],
                "date": cells[4],
                "date_iso": iso_date(cells[4]),
                "department": cells[5],
                "press": cells[6],
                "docid": docid,
                "cdbid": cdbid,
                "pdf_url": href,
                "pdf_file": "",
                "pdf_status": "pending",
                "file_size": "",
                "downloaded_at": "",
                "error": "",
            }
        )
    return rows, soup


# --------------------------------------------------------------------------
# Metadata harvesting
# --------------------------------------------------------------------------

def goto_checked(
    client: GazetteClient,
    filters: Filters,
    seg: Dict[str, Any],
    page: int,
) -> Tuple[List[Dict[str, str]], str]:
    """Jump to ``page`` and return ``(rows, status)``.

    ``status`` is ``"ok"``, ``"end"`` (page does not exist) or ``"error"``
    (network/postback failed after a retry).  ASP.NET clamps an out-of-range
    page to the last page, so the first ``sr_no`` is checked against the
    expected value to detect the end of the result set.
    """
    expected = (page - 1) * PAGE_SIZE + 1
    for attempt in range(2):
        try:
            html = client.goto_page(page)
            page_rows, _ = parse_result(html)
            if not page_rows:
                return [], "end"
            if int(page_rows[0]["sr_no"]) != expected:
                log.info(
                    "Page %s returned sr %s instead of %s; treating as end of results",
                    page, page_rows[0]["sr_no"], expected,
                )
                return [], "end"
            return page_rows, "ok"
        except (FatalError, ValueError) as exc:
            log.warning("Page %s request failed (attempt %d): %s", page, attempt + 1, exc)
            if attempt == 0:
                try:
                    client.load()
                    client.search(filters, seg["year_value"], seg["from"], seg["to"])
                except FatalError:
                    pass
    return [], "error"


def run_segment(
    args: argparse.Namespace,
    filters: Filters,
    seg: Dict[str, Any],
    rows: List[Dict[str, str]],
    seen: set,
    csv_path: Path,
    state: Dict[str, Any],
    state_path: Path,
) -> None:
    log.info(
        "Year %s  range=%s..%s  starting at page %s",
        seg["year"],
        seg["from"] or "-",
        seg["to"] or "-",
        seg.get("next_page", 1),
    )
    client = GazetteClient(timeout=args.timeout, retries=args.retries, delay=args.delay)
    try:
        client.load()
        html = client.search(filters, seg["year_value"], seg["from"], seg["to"])
    except FatalError as exc:
        log.error("Could not start search for year %s: %s", seg["year"], exc)
        return

    page_rows, _ = parse_result(html)
    if not page_rows:
        log.info("No records for year %s", seg["year"])
        seg["done"] = True
        save_json(state_path, state)
        return

    # The site's Part dropdown is ignored by the server, so when a Part is
    # requested the matching is done here while all pages are still scanned.
    part_target = ""
    if filters.part != "0":
        label = client.part_label(filters.part)
        if not label:
            log.error("Unknown Part value %s; available values are 1..31", filters.part)
            seg["done"] = True
            save_json(state_path, state)
            return
        part_target = normalize_part(label)
        log.info("Part %s ('%s') is filtered client-side (site ignores the dropdown)", filters.part, label)

    def wanted(item: Dict[str, str]) -> bool:
        return not part_target or normalize_part(item["gazette_part"]) == part_target

    page = max(1, int(seg.get("next_page", 1)))
    if page > 1:
        log.info("Resuming at page %s", page)
        page_rows, status = goto_checked(client, filters, seg, page)
        if status == "end":
            seg["done"] = True
            save_json(state_path, state)
            return
        if status == "error":
            log.error("Could not resume year %s at page %s; will retry on next run", seg["year"], page)
            return
    else:
        expected = 1
        if int(page_rows[0]["sr_no"]) != expected:
            log.warning("Unexpected first row on page 1: %s", page_rows[0]["sr_no"])

    while page_rows:
        added = 0
        matches = [item for item in page_rows if wanted(item)]
        for item in matches:
            key = item["cdbid"] or item["docid"]
            if key in seen:
                continue
            seen.add(key)
            rows.append(item)
            added += 1

        seg["records"] = int(seg.get("records", 0)) + added
        seg["next_page"] = page + 1
        state["records"] = len(rows)
        save_rows(csv_path, rows)
        save_json(state_path, state)
        log.info(
            "Year %s page %s: +%d rows (total %d/%d)",
            seg["year"], page, added, len(rows), args.limit,
        )

        if len(rows) >= args.limit:
            log.info("Target of %d records reached; stopping metadata harvest", args.limit)
            return

        page += 1
        time.sleep(args.delay)
        page_rows, status = goto_checked(client, filters, seg, page)
        if status == "end":
            break
        if status == "error":
            log.error(
                "Page %s of year %s failed; stopping this year (resume will retry it)",
                page, seg["year"],
            )
            return

    log.info("Finished year %s (%d records this run)", seg["year"], seg["records"])
    seg["done"] = True
    save_json(state_path, state)


def harvest_metadata(
    args: argparse.Namespace,
    filters: Filters,
    rows: List[Dict[str, str]],
    seen: set,
    csv_path: Path,
    state: Dict[str, Any],
    state_path: Path,
) -> None:
    state["phase"] = "metadata"
    while len(rows) < args.limit:
        pending = [s for s in state["segments"] if not s["done"]]
        if not pending:
            if state["mode"] == "latest":
                oldest = min(s["year"] for s in state["segments"])
                if oldest > MIN_YEAR:
                    state["segments"].append(new_segment(oldest - 1))
                    save_json(state_path, state)
                    log.info("Limit not reached; adding year %s", oldest - 1)
                    continue
            break

        seg = pending[0]
        run_segment(args, filters, seg, rows, seen, csv_path, state, state_path)
        if len(rows) >= args.limit:
            break
        # If run_segment bailed out without marking the segment done (fatal
        # network error), don't spin forever on the same segment.
        if not seg["done"]:
            log.error("Segment year %s did not finish; stopping to avoid a loop", seg["year"])
            break

    state["phase"] = "pdfs"
    state["records"] = len(rows)
    save_json(state_path, state)
    log.info("Metadata harvest complete: %d records", len(rows))


# --------------------------------------------------------------------------
# PDF downloads
# --------------------------------------------------------------------------

_TLS = threading.local()


def thread_session() -> requests.Session:
    session = getattr(_TLS, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(
            {
                "User-Agent": USER_AGENT,
                "Accept": "application/pdf,*/*;q=0.8",
            }
        )
        _TLS.session = session
    return session


def download_one(
    url: str,
    target: Path,
    retries: int,
    timeout: float,
    delay: float,
    force: bool = False,
) -> Tuple[str, int, str]:
    """Download a PDF atomically; returns (status, size, error)."""
    if not url:
        return "no_link", 0, "missing pdf_url"
    if not force and is_valid_pdf(target):
        return "exists", target.stat().st_size, ""

    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    last_error = ""

    for attempt in range(1, max(1, retries) + 1):
        try:
            if delay:
                time.sleep(delay + random.random() * delay)
            with thread_session().get(url, timeout=timeout, stream=True) as resp:
                if resp.status_code in (408, 425, 429, 500, 502, 503, 504):
                    raise requests.HTTPError(f"HTTP {resp.status_code}", response=resp)
                resp.raise_for_status()

                total = 0
                first = True
                with part.open("wb") as fh:
                    for chunk in resp.iter_content(64 * 1024):
                        if not chunk:
                            continue
                        if first:
                            if not chunk.startswith(b"%PDF"):
                                ctype = resp.headers.get("Content-Type", "?")
                                raise ValueError(f"response is not a PDF (Content-Type={ctype})")
                            first = False
                        fh.write(chunk)
                        total += len(chunk)
                if total < 512:
                    raise ValueError(f"file too small ({total} bytes)")
                os.replace(part, target)
                return "downloaded", total, ""
        except (requests.RequestException, OSError, ValueError) as exc:
            last_error = f"{type(exc).__name__}: {exc}"
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt < retries:
                wait = min(30.0, (2 ** attempt) + random.random())
                log.debug("PDF retry %d/%d for %s in %.1fs: %s", attempt, retries, target.name, wait, exc)
                time.sleep(wait)

    return "failed", 0, last_error


def download_pdfs(
    args: argparse.Namespace,
    rows: List[Dict[str, str]],
    csv_path: Path,
    pdf_dir: Path,
    state: Dict[str, Any],
    state_path: Path,
) -> None:
    pdf_dir.mkdir(parents=True, exist_ok=True)
    todo: List[int] = []
    counts = {"exists": 0, "downloaded": 0, "failed": 0, "no_link": 0}
    docid_counts = Counter((r.get("docid") or "").strip() for r in rows)

    def choose_filename(row: Dict[str, str]) -> str:
        docid = (row.get("docid") or "").strip()
        # A docid shared by multiple rows is ambiguous; always disambiguate.
        if docid_counts.get(docid, 0) > 1:
            return safe_pdf_name(docid, row.get("cdbid", ""))
        current = os.path.basename((row.get("pdf_file") or "").strip())
        if current.lower().endswith(".pdf"):
            return current
        legacy = legacy_pdf_name(docid)
        if is_valid_pdf(pdf_dir / legacy):
            return legacy
        return safe_pdf_name(docid, row.get("cdbid", ""))

    for idx, row in enumerate(rows):
        docid = (row.get("docid") or "").strip()
        if not docid or not row.get("pdf_url"):
            row["pdf_status"] = "no_link"
            row["error"] = "missing docid/pdf_url"
            counts["no_link"] += 1
            continue
        filename = choose_filename(row)
        target = pdf_dir / filename
        if not args.force_pdfs and row.get("pdf_status") == "r2" and row.get("pdf_file"):
            # Already uploaded to R2 and the local copy was pruned.
            counts["exists"] += 1
            continue
        if not args.force_pdfs and is_valid_pdf(target):
            row["pdf_file"] = f"pdfs/{filename}"
            row["pdf_status"] = "exists"
            row["file_size"] = str(target.stat().st_size)
            row["error"] = ""
            counts["exists"] += 1
            continue
        todo.append(idx)

    pending_total = len(todo)
    if getattr(args, "pdf_limit", 0):
        todo = todo[: args.pdf_limit]

    save_rows(csv_path, rows)
    log.info(
        "PDF phase: %d to download%s, %d already present, %d without a link",
        len(todo),
        f" (of {pending_total} pending)" if pending_total != len(todo) else "",
        counts["exists"],
        counts["no_link"],
    )
    if not todo:
        return

    lock = threading.Lock()
    processed = 0

    def task(index: int) -> Tuple[int, str, int, str]:
        row = rows[index]
        target = pdf_dir / choose_filename(row)
        status, size, error = download_one(
            row["pdf_url"],
            target,
            retries=args.retries,
            timeout=args.timeout,
            delay=args.pdf_delay,
            force=args.force_pdfs,
        )
        return index, status, size, error

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futures = {pool.submit(task, idx): idx for idx in todo}
        for future in tqdm(as_completed(futures), total=len(futures), desc="PDFs", unit="file"):
            idx, status, size, error = future.result()
            row = rows[idx]
            with lock:
                if status in ("downloaded", "exists"):
                    row["pdf_file"] = f"pdfs/{choose_filename(row)}"
                    row["file_size"] = str(size)
                    row["downloaded_at"] = datetime.now().isoformat(timespec="seconds")
                    row["pdf_status"] = status
                    row["error"] = ""
                else:
                    row["pdf_status"] = status
                    row["error"] = error
                    row["pdf_file"] = ""
                    row["file_size"] = ""
                counts[status] = counts.get(status, 0) + 1
                processed += 1
                if processed % 25 == 0:
                    save_rows(csv_path, rows)
                    state["pdfs"] = counts
                    save_json(state_path, state)

    save_rows(csv_path, rows)
    state["pdfs"] = counts
    save_json(state_path, state)

    log.info(
        "PDFs finished: %d downloaded, %d already present, %d failed, %d without link",
        counts.get("downloaded", 0),
        counts.get("exists", 0),
        counts.get("failed", 0),
        counts.get("no_link", 0),
    )
    if counts.get("failed"):
        log.warning("Some PDFs failed. Re-run the same command to retry only the failures.")


# --------------------------------------------------------------------------
# Excel export
# --------------------------------------------------------------------------

def export_excel(csv_path: Path, xlsx_path: Path, rows: List[Dict[str, str]]) -> None:
    if not rows:
        log.warning("No rows to export to Excel")
        return
    try:
        import pandas as pd
        from openpyxl import load_workbook
        from openpyxl.styles import Font
    except ImportError as exc:
        log.warning("Excel export skipped (%s). Install pandas/openpyxl.", exc)
        return

    try:
        df = pd.read_csv(csv_path, dtype=str, encoding="utf-8-sig", keep_default_na=False)
        df.to_excel(xlsx_path, index=False, sheet_name="Gazettes")

        wb = load_workbook(xlsx_path)
        ws = wb.active
        header_font = Font(bold=True, color="FFFFFF")
        for cell in ws[1]:
            cell.font = header_font
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions

        # Clickable links for the PDF URL column.
        headers = {cell.value: cell.column for cell in ws[1]}
        url_col = headers.get("pdf_url")
        if url_col:
            for row_idx in range(2, ws.max_row + 1):
                cell = ws.cell(row=row_idx, column=url_col)
                if cell.value:
                    cell.hyperlink = cell.value
                    cell.style = "Hyperlink"

        for col in ws.columns:
            width = max((len(str(c.value)) for c in col if c.value is not None), default=8)
            ws.column_dimensions[col[0].column_letter].width = min(70, max(10, width + 2))
        wb.save(xlsx_path)
        log.info("Excel index written: %s", xlsx_path)
    except Exception as exc:  # noqa: BLE001 - export must never break a finished run
        log.warning("Excel export failed: %s", exc)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Scrape Gujarat e-Gazette search results and download PDFs.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Examples:\n"
            "  py gazette_scraper.py --limit 2000\n"
            "  py gazette_scraper.py --year 2025 --limit 500\n"
            "  py gazette_scraper.py --from-date 01/01/2025 --to-date 31/01/2025\n"
            "  py gazette_scraper.py --limit 2000 --metadata-only\n"
            "  py gazette_scraper.py --limit 2000 --workers 8\n"
        ),
    )
    p.add_argument("--out", default="data", help="output directory (default: data)")
    p.add_argument("--limit", type=int, default=2000, help="target number of records (default: 2000)")
    p.add_argument("--year", type=int, help="only this year (default: newest year first, walking backwards)")
    p.add_argument("--from-date", help="start date dd/mm/yyyy (requires --to-date and --year is optional)")
    p.add_argument("--to-date", help="end date dd/mm/yyyy (requires --from-date)")
    p.add_argument("--press", default="0", choices=["0", "1", "2", "3"],
                   help="0 all, 1 Gandhinagar, 2 Rajkot, 3 Vadodara")
    p.add_argument("--type", dest="gazette_type", default="1", choices=["1", "2", "3"],
                   help="1 any, 2 Ordinary, 3 Extraordinary")
    p.add_argument("--part", default="0", help="Part number 0 (all) or 1..31")
    p.add_argument("--department", default="0", help="department id 0 (all) or site id")
    p.add_argument("--workers", type=int, default=4, help="parallel PDF downloads (default: 4)")
    p.add_argument("--delay", type=float, default=0.75, help="delay between result pages, seconds")
    p.add_argument("--pdf-delay", type=float, default=0.15, help="delay before each PDF request, seconds")
    p.add_argument("--retries", type=int, default=5, help="retries per request (default: 5)")
    p.add_argument("--timeout", type=float, default=60.0, help="HTTP timeout in seconds")
    p.add_argument("--metadata-only", action="store_true", help="build the index but do not download PDFs")
    p.add_argument("--pdf-only", action="store_true", help="only download PDFs for an existing index")
    p.add_argument("--pdf-limit", type=int, default=0,
                   help="download at most N PDFs this run (0 = all; for disk-limited batching)")
    p.add_argument("--force-pdfs", action="store_true", help="re-download PDFs even if a valid file exists")
    p.add_argument("--fresh", action="store_true", help="archive old output and start from scratch")
    p.add_argument("--no-excel", action="store_true", help="skip the .xlsx export")
    p.add_argument("--verbose", action="store_true", help="debug logging")
    return p


def validate_args(p: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.limit <= 0:
        p.error("--limit must be positive")
    if args.workers <= 0:
        p.error("--workers must be positive")
    if args.retries <= 0:
        p.error("--retries must be positive")
    if args.pdf_limit < 0:
        p.error("--pdf-limit cannot be negative")
    if args.delay < 0 or args.pdf_delay < 0:
        p.error("delays cannot be negative")
    if bool(args.from_date) != bool(args.to_date):
        p.error("--from-date and --to-date must be provided together")
    if args.from_date and args.year:
        p.error("use either --year or --from-date/--to-date, not both")
    if args.metadata_only and args.pdf_only:
        p.error("--metadata-only and --pdf-only are mutually exclusive")
    if args.year is not None and not (MIN_YEAR <= args.year <= MAX_YEAR):
        p.error(f"--year must be between {MIN_YEAR} and {MAX_YEAR}")
    if args.from_date:
        try:
            d1 = parse_ddmmyyyy(args.from_date)
            d2 = parse_ddmmyyyy(args.to_date)
            if d1 > d2:
                p.error("--from-date must be on or before --to-date")
            if d1.year < MIN_YEAR:
                p.error(f"--from-date must be {MIN_YEAR} or later")
        except ValueError:
            p.error("dates must be in dd/mm/yyyy format")
    try:
        part = int(args.part)
        if not 0 <= part <= 31:
            raise ValueError
    except ValueError:
        p.error("--part must be 0 (all) or 1..31")
    try:
        int(args.department)
    except ValueError:
        p.error("--department must be a numeric id")


def build_signature(args: argparse.Namespace, filters: Filters) -> str:
    payload = {
        "press": filters.press,
        "type": filters.gazette_type,
        "part": filters.part,
        "department": filters.department,
        "issue_no": filters.issue_no,
        "extra_no": filters.extra_no,
        "year": args.year,
        "from": args.from_date,
        "to": args.to_date,
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True).encode()).hexdigest()[:16]


def build_initial_segments(args: argparse.Namespace) -> Tuple[List[Dict[str, Any]], str]:
    if args.from_date:
        d1 = parse_ddmmyyyy(args.from_date)
        d2 = parse_ddmmyyyy(args.to_date)
        segments: List[Dict[str, Any]] = []
        for year in range(d1.year, d2.year + 1):
            start = max(d1, date(year, 1, 1))
            end = min(d2, date(year, 12, 31))
            segments.append(new_segment(year, fmt_ddmmyyyy(start), fmt_ddmmyyyy(end)))
        return segments, "range"

    if args.year:
        return [new_segment(args.year)], "year"

    return [new_segment(datetime.now().year)], "latest"


def archive_existing(out_dir: Path, csv_path: Path, state_path: Path) -> None:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    for path in (csv_path, state_path):
        if path.exists():
            backup = path.with_name(f"{path.stem}.bak-{stamp}{path.suffix}")
            path.rename(backup)
            log.info("Archived %s -> %s", path.name, backup.name)


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    validate_args(parser, args)

    out_dir = Path(args.out).expanduser().resolve()
    setup_logging(out_dir, args.verbose)

    csv_path = out_dir / "gazette_index.csv"
    xlsx_path = out_dir / "gazette_index.xlsx"
    state_path = out_dir / "state.json"

    filters = Filters(
        press=args.press,
        gazette_type=args.gazette_type,
        part=str(int(args.part)),
        department=str(int(args.department)),
    )
    signature = build_signature(args, filters)

    state = load_json(state_path)
    if state and state.get("signature") != signature:
        if not args.fresh:
            log.error(
                "Output directory %s contains a different scrape (%s). "
                "Use --fresh or a different --out directory.",
                out_dir, state.get("signature"),
            )
            return 2
        archive_existing(out_dir, csv_path, state_path)
        state = None

    if args.fresh:
        archive_existing(out_dir, csv_path, state_path)
        state = None

    if args.pdf_only:
        if not csv_path.exists():
            log.error("--pdf-only needs an existing %s", csv_path)
            return 2
        rows = load_rows(csv_path)
        if not rows:
            log.error("No rows found in %s", csv_path)
            return 2
        if state is None:
            state = {
                "signature": signature,
                "mode": "pdf-only",
                "segments": [],
                "records": len(rows),
                "created_at": datetime.now().isoformat(timespec="seconds"),
                "phase": "pdfs",
            }
        download_pdfs(args, rows, csv_path, out_dir / "pdfs", state, state_path)
        if not args.no_excel:
            export_excel(csv_path, xlsx_path, rows)
        state["phase"] = "done"
        state["updated_at"] = datetime.now().isoformat(timespec="seconds")
        save_json(state_path, state)
        return 0

    rows = load_rows(csv_path)
    if state is None:
        segments, mode = build_initial_segments(args)
        state = {
            "signature": signature,
            "mode": mode,
            "segments": segments,
            "records": len(rows),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "phase": "metadata",
        }
        log.info("Starting new scrape (%s mode) in %s", mode, out_dir)

    seen = {(r.get("cdbid") or r.get("docid") or "") for r in rows}
    seen.discard("")
    state["records"] = len(rows)
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_json(state_path, state)

    log.info(
        "Configuration: limit=%d press=%s type=%s part=%s department=%s",
        args.limit, filters.press, filters.gazette_type, filters.part, filters.department,
    )
    if rows:
        log.info("Resuming with %d existing records", len(rows))

    # Always top up if the target is not met.  A previous run may have stopped
    # mid-year (reached its limit) and marked the overall phase "done" after
    # finishing the PDFs; the pending segment must still be resumable when the
    # user raises --limit.
    if len(rows) < args.limit:
        harvest_metadata(args, filters, rows, seen, csv_path, state, state_path)

    if not args.metadata_only:
        download_pdfs(args, rows, csv_path, out_dir / "pdfs", state, state_path)

    if not args.no_excel:
        export_excel(csv_path, xlsx_path, rows)

    counts = state.get("pdfs", {})
    summary = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "mode": state.get("mode"),
        "records": len(rows),
        "csv": str(csv_path),
        "excel": str(xlsx_path) if xlsx_path.exists() else None,
        "pdf_dir": str(out_dir / "pdfs"),
        "pdfs": counts,
        "filters": asdict(filters),
    }
    save_json(out_dir / "summary.json", summary)

    state["phase"] = "done"
    state["updated_at"] = datetime.now().isoformat(timespec="seconds")
    save_json(state_path, state)

    log.info("=" * 60)
    log.info("Done. %d records indexed.", len(rows))
    log.info("CSV   : %s", csv_path)
    if xlsx_path.exists():
        log.info("Excel : %s", xlsx_path)
    log.info("PDFs  : %s", out_dir / "pdfs")
    if counts:
        log.info(
            "PDFs  : %d downloaded, %d existing, %d failed, %d no link",
            counts.get("downloaded", 0), counts.get("exists", 0),
            counts.get("failed", 0), counts.get("no_link", 0),
        )
    log.info("=" * 60)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
