# Gujarat e-Gazette Scraper

Scrapes the public Gujarat government e-Gazette search page
(<https://egazette.gujarat.gov.in/GazettesSearch.aspx>) and downloads the gazette
PDFs. It handles the site's ASP.NET `__VIEWSTATE` postbacks, paginates the result
grid, resumes interrupted runs, and produces a CSV + Excel index.

## Search portal (local MVP)

`portal/` turns the scrape into a searchable website: SQLite FTS5 over metadata
and the **extracted PDF text**, a FastAPI API, and a responsive front end with
filters, snippets and direct PDF links.

```powershell
py -m pip install -r requirements.txt

# 1) build the metadata index
py portal/build_db.py

# 2) extract text from every PDF (cached, resumable)
py portal/extract_text.py

# 3) rebuild so the text is included in full-text search
py portal/build_db.py

# 4) run it
py -m uvicorn portal.app:app --host 127.0.0.1 --port 8000
```

Open <http://127.0.0.1:8000>. Or use the batch files: run
`setup_portal.bat` once (it installs dependencies and builds both indexes),
then `run_portal.bat` to start the server. Stop the server before re-running
`setup_portal.bat`, because it recreates the database.

The current 2,000-record snapshot covers 22 Oct – 3 Dec 2026, with 2,000 PDFs
and 2,000 text-indexed documents. Try searches like `land acquisition`,
`reservation`, `Revenue`, or an issue number.

### Used by LRMS

LRMS (Land Master → record Output → **Gazettes** tab, and the `/gazettes`
page) calls this service server-side via `GAZETTE_API_URL`:

- `GET /api/gazettes` — full-text + filter search
- `GET /api/meta` — facets
- `GET /api/land-match?village=&village_gu=&taluka=&numbers=` — gazettes that
  mention one land record, in tiers: `survey` (village within 30 tokens of a
  block/survey no.), `document` (both in the same gazette), `village`
  (village only). Village is tried in English and Gujarati, numbers in Latin
  and Gujarati digits.
- `GET /pdfs/{file}` — proxied by LRMS so the key stays server-side

Set `GAZETTE_API_KEY` on this service (and the same value in LRMS) when it is
reachable from the internet; requests to `/api/*` and `/pdfs/*` then need the
`X-API-Key` header. The bundled UI does not send it, so leave it unset for
local browsing.

For the 44k scaling plan, loading data into another website, query/load
balancing and the RAG phase, see **[ARCHITECTURE.md](ARCHITECTURE.md)**.

> **Repository note:** the `data/pdfs/` folder (1.3 GB) is excluded from git.
> The prebuilt SQLite databases are committed, so search works immediately, but
> PDF links will 404 until you restore the files:
> `py gazette_scraper.py --out data --pdf-only`.

## What the scraper produces

```
data/
├── gazette_index.csv     # metadata for every record
├── gazette_index.xlsx    # same index, formatted + clickable PDF links
├── pdfs/                 # downloaded gazette PDFs, named by the site's docid
├── state.json            # resume state (page cursor, PDF counters)
├── summary.json          # run summary
└── scraper.log           # full log
```

Index columns: `sr_no, issue_no, gazette_type, gazette_part, date, date_iso,
department, press, docid, cdbid, pdf_url, pdf_file, pdf_status, file_size,
downloaded_at, error`.

## Install

```powershell
py -m pip install -r requirements.txt
```

(Python 3.10+; tested with Python 3.12 on Windows.)

## Default run: latest ~2000 records

```powershell
py gazette_scraper.py --limit 2000
```

This searches from the current year backwards (newest first), across all presses
and gazette types, and downloads each PDF. Because a result page holds 10 rows,
the final count can be up to 9 above `--limit` (e.g. 2009 for `--limit 2000`).

Or double-click / run:

```powershell
.\run_latest_2000.bat
```

## Useful options

```powershell
# Metadata only (fast, no PDFs)
py gazette_scraper.py --limit 2000 --metadata-only

# A specific year
py gazette_scraper.py --year 2025 --limit 500

# A date range (dd/mm/yyyy)
py gazette_scraper.py --from-date 01/12/2025 --to-date 31/12/2025

# Filter by press / type / part / department
py gazette_scraper.py --year 2025 --press 1 --type 3 --part 11 --limit 200
#   --press      0 all, 1 Gandhinagar, 2 Rajkot, 3 Vadodara
#   --type       1 any, 2 Ordinary, 3 Extraordinary
#   --part       0 all, 1..31 (site's Part No. dropdown)
#   --department 0 all, or a department id from the site

# Download PDFs for an index you already built
py gazette_scraper.py --out data --pdf-only

# Faster downloads, or a gentler pace
py gazette_scraper.py --limit 2000 --workers 8
py gazette_scraper.py --limit 2000 --workers 2 --pdf-delay 0.5
```

Other flags: `--out DIR`, `--retries N`, `--timeout SECONDS`, `--delay SECONDS`
(between result pages), `--pdf-delay SECONDS` (before each PDF), `--force-pdfs`,
`--no-excel`, `--fresh`, `--verbose`.

## Resume / re-run behaviour

Simply run the same command again:

- Metadata resumes from the saved page cursor in `state.json` (it re-establishes
  the search, then jumps directly to the saved page).
- PDFs already on disk are validated by their `%PDF-` header and skipped.
- Failed PDFs are retried on the next run.
- Raising `--limit` after a completed run continues from where it stopped.

`--fresh` archives the existing CSV/state with a timestamp and starts over. The
`pdfs/` folder is left in place, so unchanged files are reused.

## Notes

- The site shows 10 records per page; pagination is a `__doPostBack` post that
  this scraper replays while carrying the current ViewState.
- The site accepts the Press, Gazette Type and Department filters, but it
  **ignores its own Part dropdown** (it returns every Part regardless). `--part`
  therefore filters client-side: the scraper still scans all pages but only
  keeps rows whose gazette part matches the requested label. This can mean
  scanning many more pages for a narrow Part.
- The initial search for a year takes ~20–30 seconds server-side; later pages
  are much faster.
- PDFs are written to a `.part` file and renamed only after a valid `%PDF-`
  header is confirmed, so an interrupted download never leaves a corrupt file.
- The site occasionally reuses a `docid` for two different documents (different
  `cdbid`). Downloaded filenames therefore append the full `cdbid` when needed,
  so one file never overwrites another.
- Defaults (`--delay 0.75`, `--workers 4`) are intentionally polite. Increase
  them only if the server is comfortable with it.
- Only publicly available gazette records are accessed; please respect the
  site's terms of use and avoid aggressive scraping.
