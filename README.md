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

The committed snapshot covers 2,000 records (22 Oct – 3 Dec 2026). Try
searches like `land acquisition`, `reservation`, `Revenue`, or an issue number.

### Growing to 44k and refreshing

```powershell
run_44k.bat          # scrape to 44,000 (resumable), then refresh_index.bat
refresh_index.bat    # rebuild from data\ and swap it in while the portal runs
```

`refresh_index.bat` builds into `portal/gazettes_new.db`, extracts text for new
PDFs (cached in `portal/text.db`), rebuilds, then `portal/swap_db.py` replaces
the live index (previous one kept as `portal/gazettes_prev.db`). Progress:
`data/scraper.log`, milestones in `data/run_44k.log`.

At 44k the databases outgrow GitHub's 100 MB file limit (~1 GB index, ~300 MB
text), so they cannot be committed like the 2k snapshot.

### Cloudflare R2 storage and monthly updates

PDFs and the index are stored in the R2 bucket **`gazattes`** (R2 bucket names
must be lowercase). Copy `.env.example` to `.env` and fill in the R2 token, then:

```powershell
py r2_store.py create-bucket   # once (token needs Admin Read & Write)
py r2_store.py check           # credentials + bucket reachable
py r2_store.py sync-pdfs       # upload data\pdfs (only missing files)
py r2_store.py upload-index    # CSV + gazettes.db + text.db -> index/
```

Bucket layout: `pdfs/<file>.pdf`, `index/…`, `index/history/<date>/gazette_index.csv`.
Make the bucket public (r2.dev or a custom domain) and set
`GAZETTE_PDF_BASE_URL=<public url>/pdfs` on the portal so links go straight to R2.
With `R2_PRUNE_LOCAL=1` local PDFs are deleted once confirmed in R2; their CSV
rows get `pdf_status=r2`, so the index keeps them and the scraper won't re-download.

`monthly_update.bat` (scheduled task **GazetteMonthlyUpdate**, 02:00 on the 1st,
created by `register_monthly_task.bat`) scrapes the last 45 days into
`data/monthly/`, merges new gazettes into `data/gazette_index.csv`, downloads
their PDFs, runs `refresh_index.bat`, then syncs to R2. Log:
`data/monthly_update.log`. It refuses to run while another scraper is running.

### Used by LRMS

LRMS (Land Master → record Output → **Gazettes** tab, and the `/gazettes`
page) calls this service server-side via `GAZETTE_API_URL`:

- `GET /api/gazettes` — full-text + filter search
- `GET /api/meta` — facets
- `GET /api/land-match?village=&village_gu=&taluka=&taluka_gu=&district=&district_gu=&numbers=`
  — gazettes that mention one land record (`portal/land_match.py`, tests:
  `py -m unittest portal.test_land_match`). Tiers: `survey` (a block/survey
  no. near the village name; parent no. 497 for 497/2 at a shorter distance),
  `document` (both in the same gazette), `village` (village only). Matching
  runs on a normalised copy of each body (`gazettes_norm` + `norm_fts`, built
  by `build_db.py`): Latin = Gujarati digits, and the Gujarati signs PDF
  extraction breaks are repaired. A village followed by another taluka/district
  label ("Ta. Talod") is skipped. Each hit is read as `land` / `mention` /
  `address` from the vocabulary around it, with `relevance` and `reasons`.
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

## Running on a VPS (data in R2)

The PC that runs the big scrape pushes everything to the R2 bucket
(`push_44k.bat`: PDFs + `index/gazette_index.csv`, `index/gazettes.db`,
`index/text.db`). The VPS holds only the code; it pulls the data from R2.

1. Pick an India region (Mumbai); the e-Gazette site may refuse foreign
   datacenter IPs. 2 vCPU / 4 GB RAM / 40 GB disk is plenty, since PDFs live in R2.
2. `git clone` the code to `/opt/gazetters` and create `.env` from
   `.env.example` with the `R2_*` keys and a long random `GAZETTE_API_KEY`.
3. `sudo DOMAIN=gazettes.example.com EMAIL=you@example.com bash deploy/setup_vps.sh`
   installs Python + nginx, runs `r2_store.py pull-index`, starts
   `gazette-portal.service` (uvicorn on 127.0.0.1:8000 behind nginx + HTTPS)
   and enables `gazette-monthly.timer` (1st of each month, 02:00 IST).
4. In Vercel (LRMS): `GAZETTE_API_URL=https://<domain>`, `GAZETTE_API_KEY=<same key>`.

Monthly on the VPS, `monthly_update.py` scrapes the last 45 days, merges,
downloads the new PDFs, rebuilds with `refresh_index.py` (the cross-platform
twin of `refresh_index.bat`), uploads the new PDFs + index to R2, and prunes the
local PDF copies (`R2_PRUNE_LOCAL=1`). LRMS re-checks every Land Master record
against the new index over the next night (its daily `/api/gazettes/rescan`).

PDFs whose local copy is gone are served through 10-minute presigned R2 links
(`/pdfs/<file>` answers 302), so the bucket can stay private.

Once the VPS is live, it is the only writer: disable the Windows task
(`schtasks /Change /TN GazetteMonthlyUpdate /DISABLE`), or the two would race on
the bucket. To move a newer index built elsewhere onto the VPS, upload it to R2
and run `python r2_store.py pull-index --if-changed` there.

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
