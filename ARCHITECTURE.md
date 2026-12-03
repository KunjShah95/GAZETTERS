# Architecture and scaling plan

This document answers the "what next?" questions: whether to build RAG, how to
load tens of thousands of records into another website, and whether query/load
balancing is needed.

## Short answer

1. **Build the searchable catalog first.** Metadata + full-text search over the
   PDF text is the product. RAG (embeddings + an LLM) is an optional layer on
   top, not a replacement for filters and exact search.
2. **44,000 records is small for a database.** One Postgres (or even SQLite)
   instance handles it easily. Do not build sharding, read replicas or query
   load-balancing at this scale.
3. **The heavy parts are the PDFs, text extraction and OCR**, not the 44k rows.
4. **"Balancing" only matters in the retrieval sense**: combine metadata filters,
   keyword search (BM25) and vector search, then rerank. That is hybrid search,
   not infrastructure load-balancing.

## What is built

```
Scraper (gazette_scraper.py)
  ├── data/gazette_index.csv          metadata, 2,000 rows
  ├── data/pdfs/                      2,000 PDFs, ~1.34 GB
  └── data/gazette_index.xlsx         formatted index

Portal
  ├── portal/gazettes.db              SQLite + FTS5, ~28 MB
  ├── portal/text.db                  extracted text, ~19 MB (12 MB text)
  ├── portal/app.py                   FastAPI API + PDF serving
  ├── portal/templates/index.html     search UI
  └── portal/static/                  CSS / JS / favicon
```

The current index covers the newest 2,000 records (22 Oct – 3 Dec 2026), all
with PDFs and all with a text layer. Search spans issue number, department,
press, type, part and the **full PDF text**, with highlighted snippets.

## The two different workloads

| User goal | Correct tool |
|---|---|
| "Revenue Department, Part I-B, November 2026" | SQL filters + FTS/BM25 |
| "What changed in land acquisition rules?" | hybrid retrieval + LLM, with citations |

A database is precise and cheap. A vector index is fuzzy and expensive. A good
gazette product uses filters first, then semantic retrieval inside the filtered
set. RAG without metadata filters performs poorly on legal/administrative
documents because issue numbers, parts and departments are exact concepts.

## Data at 44k scale (rough estimates)

| Item | 2k now | 44k projection |
|---|---:|---:|
| Metadata | ~1 MB CSV | ~20 MB CSV |
| PDFs | 1.34 GB | ~28–30 GB |
| Extracted text | 12 MB | ~250–300 MB |
| SQLite DB | 28 MB | ~500–700 MB |
| Text extraction time | 67 s (4 workers) | ~25–40 min |
| Scrape time (metadata + PDFs) | ~20 min | several hours (run overnight) |

Those are comfortable sizes for a single server. The PDFs belong in object
storage (Cloudflare R2, S3, Backblaze B2) with a CDN, not in the database and
not in a WordPress media library.

## Loading 44k records into another website

### Recommended: API-backed catalog

```
Browser → Next.js/Astro frontend → FastAPI/Postgres API → object storage (PDFs)
```

1. **Scrape more records.** Re-run the scraper with a larger target; it resumes
   from the saved page cursor and walks back through years:
   ```powershell
   py gazette_scraper.py --limit 44000 --out data --workers 3 --delay 0.75
   ```
   Run it overnight and keep the delays polite.
2. **Validate.** Count rows, deduplicate on `cdbid`, verify every PDF starts
   with `%PDF-`, record SHA-256 hashes. The scraper now disambiguates duplicate
   docids with the cdbid, so filenames stay unique.
3. **Extract text.** Resumable, cached per document:
   ```powershell
   py portal/extract_text.py --workers 4
   ```
4. **Build the index.**
   ```powershell
   py portal/build_db.py
   ```
5. **Move PDFs to object storage.** Upload `data/pdfs/` to R2/S3, make the bucket
   public (or sign URLs), and set:
   ```powershell
   $env:GAZETTE_PDF_BASE_URL = "https://cdn.example.com/gazettes"
   ```
   The API will emit CDN URLs instead of `/pdfs/...`.
6. **Migrate SQLite to Postgres** when you need concurrent writers, multiple app
   instances, or managed backups. The schema is ordinary SQL; the FTS5 table
   becomes `tsvector` + GIN, or you add Meilisearch/Typesense for faceting.
7. **Serve it.** A $5–20/month VPS or Render/Railway/Fly instance is enough.
   Put Cloudflare in front for caching and rate limiting.

### Other website options

| Option | Fit | Notes |
|---|---|---|
| API + custom frontend | Best | Full control, fast, easy filters and PDF links |
| Headless CMS (Strapi, Directus) | Good for editors | 44k entries is a lot; use external DB for bulk data |
| Static site + Pagefind/Typesense | Good for read-only | Don't generate 44k HTML pages at build time |
| WordPress custom post type | Possible, painful | 44k media items is heavy; use S3 offload + FacetWP; still slower than an API |

**Bulk import:** use `COPY` (Postgres) or a single transaction (SQLite). Create
indexes **after** the import, then `ANALYZE`. Never insert PDFs as BLOBs.

**Stable URLs:** `/gazette/{date}-{type}-{part}-{issue}-{docid}` or a short
`cdbid` slug. Keep one canonical catalog and sync other sites via API/JSON; do
not maintain 44k rows in two places.

**SEO:** server-render the result pages if search engines must index them, add a
sitemap, canonical URLs, and `Dataset` structured data. A JS-only search page is
fine for users but weak for indexing individual gazettes.

## "Balancing query" and load balancing

### If you mean infrastructure load balancing: not needed

44k rows is tiny. A single Postgres instance serves thousands of metadata
queries per second with the right indexes. Do this instead:

- Index `published_date`, `year`, `department`, `gazette_type`, `gazette_part`,
  `press`.
- Paginate (20–50 per page); never return 44k rows in one response.
- Put PDFs behind a CDN.
- Cache `/api/meta` and popular searches (HTTP cache or Redis).
- Use connection pooling when you run multiple app workers.
- Add a read replica only when CPU/connection metrics say so.

### If you mean balancing keyword vs semantic retrieval: yes

Hybrid retrieval is the right architecture:

1. Parse the query into structured filters where possible ("2024 Revenue land
   acquisition" → `year=2024`, `department=Revenue`, text=`land acquisition`).
2. Apply metadata filters first.
3. Run BM25/FTS and vector search over the filtered subset.
4. Fuse results (reciprocal rank fusion or weighted scores).
5. Rerank the top 30–50 with a cross-encoder if quality justifies the cost.
6. Return snippets with `docid` and page numbers; never answer without sources.

Tune this only against an evaluation set (30–50 real queries with expected
documents). Otherwise you are guessing.

### If you mean distributing OCR/embedding work: use a queue

Extraction and embedding are batch jobs. Use RQ/Celery or a simple worker pool;
never do them inside a web request. The extraction script is already resumable.

## RAG: when and how

Do RAG **after** the catalog, text extraction and evaluation set exist.

1. **Chunk by page/section**, not arbitrary characters. Keep `docid`, page
   number, date, department and part in every chunk's metadata.
2. **Embed** with a multilingual model (BGE-M3, multilingual-e5, Cohere
   multilingual) because the gazettes mix Gujarati and English. Test retrieval on
   real Gujarati queries.
3. **Store** vectors in pgvector (one database, simplest) or Qdrant/Weaviate if
   you outgrow it.
4. **Retrieve** with metadata filters + BM25 + vector, then rerank.
5. **Answer** with citations: quote the snippet, link to `docid#page=N`, and say
   "not found" when the evidence is weak.
6. **Evaluate** faithfulness and citation accuracy; legal/government content
   cannot tolerate invented answers.
7. **OCR fallback:** some older PDFs may be scans. `ocrmypdf` + Tesseract
   (`guj+eng`) or a cloud OCR handles them. The current 2k sample is 100% text.

## Deployment sketch

**MVP (current):**

```powershell
py portal/build_db.py
py portal/extract_text.py
py portal/build_db.py
py -m uvicorn portal.app:app --host 0.0.0.0 --port 8000
```

**Production:**

- App: Render/Railway/Fly/VPS (2 vCPU, 4 GB RAM is plenty for 44k).
- Database: managed Postgres (Neon/Supabase/RDS).
- PDFs: R2/S3 + Cloudflare CDN.
- Search: Postgres FTS initially; Meilisearch/Typesense if you need typo
  tolerance, facets and instant search.
- Monitoring: uptime check, slow-query log, error tracking.
- Legal: this is an unofficial mirror of public records. Keep the disclaimer,
  link to the official portal, and respect the source site's terms.

## Immediate next steps

1. Use the current 2k portal to validate the UX and search quality.
2. Add 30–50 real test queries; measure whether metadata + FTS returns the right
   notifications.
3. Scale the scrape to 44k overnight.
4. Extract text for all of them (resumable).
5. Move PDFs to object storage and deploy the API.
6. Only then add vector search/RAG, with citations and evaluation.
