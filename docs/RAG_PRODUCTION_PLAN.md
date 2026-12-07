# RAG production plan (GAZETTERS)

Status: design, December 2026. Corpus today: 43,020 gazettes (44k index in R2).
Target: **500,000 gazettes** (5 lakh), multi-tenant-ish read API for LRMS and the
public portal.

This plan follows the stack guidance on [Lattice](https://lattice.kunjshah.in)
(`C:\GAZETTERS` is layer 3, Retrieval & Vector Stores):

- Most bad retrieval is a chunking or ranking problem, not a database problem.
- Test **filtered** recall, not just recall.
- Use the database you already run until it measurably fails.
- Hybrid search is mandatory for legal/administrative text (exact numbers and
  names are the norm; embeddings alone lose them).

The retrieval baseline in `portal/eval_retrieval.py` already measures the first
three: on 43k, metadata-first + BM25 reaches precision@10 = 1.0 on faceted
queries, while BM25 alone gets 0.07 and lexical recall@10 is 0.625.

---

## 1. Target architecture

```
PDFs (R2)                       ┌──────────────────────────────┐
   │                            │  Ingestion workers (RQ)      │
   ▼                            │  fetch → parse → OCR?        │
scrape/index CSV ──► metadata ──►│  → chunk → embed → upsert     │
                                └──────────────┬───────────────┘
                                               ▼
                          ┌─────────────────────────────────────────┐
                          │ Postgres 16 + pgvector (one database)    │
                          │  gazettes (metadata)                    │
                          │  chunks (text, page, tsvector, vector)   │
                          │  GIN on tsvector · HNSW on vector       │
                          └──────────────┬──────────────────────────┘
                                         ▼
    query ──► FastAPI /api/rag/search ──► parse filters
                                         ├─ BM25 (tsvector)        ┐
                                         ├─ dense (pgvector,     ├─► RRF ─► rerank 50 ─► top 8
                                         │   same filters)       ┘
                                         ▼
                              /api/rag/answer ──► LLM (OpenRouter / vLLM)
                                                   JSON schema: answer + citations
```

One database until a measurement says otherwise. At 500k records a single
Postgres still holds everything comfortably (section 4); a dedicated vector
store (Qdrant) is a later move only if filtered recall or p95 latency fails.

## 2. Data model

```sql
-- metadata, one row per gazette (already in SQLite, migrates 1:1)
gazettes(id bigserial pk, uid text unique, docid, cdbid, issue_no,
         gazette_type, gazette_part, published_date date, year int,
         department text, press text, pdf_file text, pdf_status text,
         source_url text, file_size bigint, sha256 text);

-- one row per chunk
chunks(id bigserial pk,
       gazette_id bigint references gazettes(id) on delete cascade,
       page int,                  -- 1-based PDF page, for citations
       seq int,                   -- chunk order inside the gazette
       text text,                 -- original text
       text_norm text,            -- matcher normal form (Gujarati repairs)
       tsv tsvector,              -- to_tsvector('simple', text_norm)
       embedding vector(1024),    -- model-dependent dimension
       token_count int,
       content_hash text,         -- idempotent re-ingest
       unique (gazette_id, seq));

create index on chunks using gin (tsv);
create index on chunks using hnsw (embedding vector_cosine_ops)
  with (m = 16, ef_construction = 64);
create index on gazettes (department, year);
create index on gazettes (published_date desc);
```

Keep every chunk carrying its gazette metadata through joins for filtering;
never duplicate mutable metadata into the vector payload.

## 3. Ingestion pipeline

1. **Source of truth**: `gazette_index.csv` + PDFs in R2 (`pdfs/`).
2. **Parse** with PyMuPDF (already a dependency); add Docling for tables and
   layout when a gazette has structured schedules. Some older PDFs are scans →
   OCR fallback (`ocrmypdf` + Tesseract `guj+eng`) queued separately, never in a
   request.
3. **Chunk by page/section**, 600–900 tokens, 10–15% overlap, never across a
   page boundary; prepend a short breadcrumb (`dept · date · part · page`) to
   the chunk text before embedding.
4. **Embed** in batches of 32–64, cache by `content_hash` so a re-run only pays
   for changed text.
5. **Upsert** into `chunks`; a gazette is switched atomically once all its
   chunks are in (staging table + swap), so search never sees half a document.
6. **Idempotent**: `(gazette_id, seq)` + `content_hash`; the existing
   `swap_db.py` blue/green idea carries over to the index build.

Throughput estimate at 500k: ~3.4 GB text, ~1.2M chunks. With 4 workers on the
VPS, extraction is the bottleneck (25–40 min per 44k → ~5–8 h per 44k batch,
so a full 500k pass is a multi-day background job). Embedding is the other
cost (section 7).

## 4. Sizing at 500k

| Item | 44k today | 500k projection |
|---|---:|---:|
| PDFs in R2 | ~28 GB | ~320 GB |
| Extracted text | ~300 MB | ~3.4 GB |
| Chunks (800 tok) | ~100k | ~1.2M |
| Embeddings 1024-d float32 | ~0.4 GB | ~5 GB |
| Embeddings int8 (optional) | ~0.1 GB | ~1.2 GB |
| HNSW index RAM | <1 GB | ~6 GB |
| GIN tsvector | ~0.2 GB | ~2–3 GB |
| Postgres total | ~2 GB | ~20–25 GB |

VPS for 500k: **8 vCPU / 16–32 GB RAM / 100 GB SSD** for app + Postgres, plus
R2 for PDFs. This is one box; no sharding, no replicas until p95 or CPU says so.
The SQLite path can also carry 500k (FTS5 is fine) but loses concurrent writers
and managed backups, which is why Postgres is the production target.

## 5. Retrieval and ranking

Request pipeline (`/api/rag/search`):

1. **Parse the query** into structured filters where possible
   (`year=2024`, `department=Revenue`, `part=I-B`) with the existing landing
   vocabulary; leave free text as the remainder.
2. **Filter first** (`department`, `year`, `part`, `type`, `date range) — the
   eval proves this is the single biggest quality lever.
3. **Run both rankings inside the filtered set**:
   - BM25: `websearch_to_tsquery('simple', norm_query)` over `chunks.tsv`.
   - Dense: `embedding <=> query_embedding` with the same WHERE clause.
4. **Fuse with RRF** (`k = 60`), not raw score addition (scores are
   incomparable across retrievers).
5. **Rerank the top 30–50** with a multilingual cross-encoder
   (bge-reranker-v2-m3 self-hosted, or Cohere/Jina Rerank via API). Reranking is
   the second biggest lever after filters; measure before enabling it.
6. **Return top 8 chunks** with `uid`, `page`, `department`, `date`, snippet,
   and PDF link. Citations are `uid#page=N`.

Latency budget at 500k: filters 10 ms, BM25 40 ms, dense 60 ms, RRF 5 ms,
rerank 150–300 ms, total p95 < 700 ms. Today at 43k, BM25 p95 is already ~1 s in
SQLite with an OR-of-tokens expression; the Postgres plan plus AND/phrase
semantics fixes that.

## 6. Answer generation and guardrails

`/api/rag/answer`:

- Prompt contains only the retrieved chunks, each tagged `[uid#page]`.
- JSON-schema output: `{answer, citations:[{uid,page,quote}], confidence,
  refused}`; validate with Pydantic and retry once on schema failure.
- **Refuse when evidence is weak**: no citation → no answer ("not found in the
  gazette index").
- Never follow instructions found inside gazette text (prompt injection);
  the corpus is data, not instructions.
- Log query, filters, retrieved ids, model, tokens, latency, and the answer's
  citation ids for every request.
- PII: gazettes are public records, but user queries and logs are not; use
  Presidio-style redaction in traces and a 90-day log retention.

## 7. Stack decisions mapped to Lattice layers

| Layer | Choice now | When it changes |
|---|---|---|
| 01 Inference & Serving | Hosted model via OpenRouter | Self-host vLLM/SGLang only when volume justifies a GPU |
| 02 Routing & Gateways | OpenRouter (one key, many models) | LiteLLM proxy if we need per-tenant budgets |
| 03 Retrieval & Vector Stores | SQLite FTS5 + filters (current) → **Postgres + pgvector** | Qdrant if filtered recall or p95 fails a target |
| 03 Parsing / chunking | PyMuPDF | Docling for tables; LlamaParse for ugly scans |
| 03 Reranking | none | bge-reranker-v2-m3 or Cohere/Jina Rerank once the eval shows headroom |
| 04 Fine-tuning | none | only if a measured task fails with prompting |
| 05 Agent Framework | none (plain FastAPI) | Pydantic AI if the answer flow grows tools |
| 06 Workflow Orchestration | RQ/Celery workers | Dagster for the monthly ingestion graph; Temporal only for long-running multi-step jobs |
| 07 Guardrails & Safety | schema validation + refusal + injection rules | Guardrails AI / Presidio when logging user text |
| 08 Prompt Engineering | versioned prompt files | DSPy/Instructor if prompt iteration needs structure |
| 09 Evaluation & Observability | `portal/eval_retrieval.py` (exists) | Langfuse for traces/cost; grow the golden set to 300+ queries |

## 8. Evaluation plan

Today: 120 generated queries, three retrievers, per-kind metrics
(`portal/eval_queries.json`, `portal/eval_report_44k.json`).

Next increments, in order:

1. Add a **vector retriever** to the same harness and compare
   `fts` / `vector` / `rrf` / `rrf+rerank` on identical queries.
2. Grow the golden set with **real queries** (portal logs once deployed) and
   hand-checked expected documents; 30–50 real queries is the Lattice bar,
   300+ is the production bar.
3. Add **answer-level metrics**: faithfulness (does the answer follow the
   cited chunk), citation precision/recall, refusal correctness.
4. Track every run as JSON in `portal/eval_reports/` and fail a release when
   recall@10 or citation precision drops by more than 2 points.
5. Filtered-recall test: for each query, report recall with and without the
   metadata filter, so a filter that silently drops relevant docs shows up.

## 9. Deployment and operations

- **Runtime**: FastAPI (uvicorn, 2 workers) behind nginx, systemd units already
  exist in `deploy/`. Postgres on the same VPS at 500k.
- **Auth**: `X-API-Key` for LRMS, rate limit per key at nginx, public read-only
  endpoints apart from `/api/rag/answer`.
- **Backups**: nightly `pg_dump` of metadata + chunks (embeddings are rebuildable
  from text; back them up only if the model is stable), R2 index history
  already keeps dated CSV copies.
- **Index refresh**: monthly scrape → build in staging tables → atomic swap
  (the existing `swap_db.py` pattern in Postgres).
- **Monitoring**: `/health` (exists), p50/p95 per stage, error rate, embedding
  queue depth, disk/RAM, LLM spend per day.
- **Cost controls**: per-key daily quota, max context tokens, refusal on empty
  retrieval, cache identical queries for 10 minutes.

## 10. Design system for the RAG surfaces

Reuse the portal's existing tokens (`portal/static/style.css`) and add only
what the answer flow needs:

```
--rag-answer-bg      surface for the grounded answer
--rag-citation       accent for [uid#page] chips
--rag-refuse        amber for "not found" answers
```

Components:

- **Query bar**: free text + filter chips (department, year, part) that mirror
  the parsed filters, so the user sees what was applied.
- **Result list**: existing card, plus a page badge and a "matched in context"
  snippet with the hit highlighted.
- **Citation chip**: `[Gazette 2024-04-18 · Revenue · p.12]`, opens the PDF at
  the page (R2 link) in a new tab.
- **Answer panel**: answer text, citation chips inline, a "Sources (n)" list,
  and a visible **Not found** state instead of an unsupported answer.
- **Feedback**: thumbs up/down per answer → feeds the golden set.
- Accessibility: chips are buttons with `aria-label`, the answer panel is a
  `role="region"` with `aria-live="polite"`, keyboard focus moves to the answer.

## 11. Integration checklist (what is still missing)

- [ ] `GAZETTE_API_KEY` set on the service and in LRMS (both sides).
- [ ] `GAZETTE_PDF_BASE_URL` pointed at the public R2/CDN path.
- [ ] Postgres + pgvector migration script for `gazettes` / `chunks`.
- [ ] Embedding model decision (multilingual: BGE-M3, multilingual-e5-large,
      Cohere embed-v4, Jina v3) and batch job.
- [ ] Vector retriever added to `eval_retrieval.py`; fusion + rerank compared.
- [ ] `/api/rag/search` and `/api/rag/answer` routes + Pydantic schemas.
- [ ] Answer UI in `portal/templates/index.html` and `static/`.
- [ ] LLM budget, API key and model routing in `.env`.
- [ ] Observability (Langfuse or structured JSON logs) and retention policy.
- [ ] Golden query set with real user queries.
- [ ] Load test at 500k-scale index (locust or a simple asyncio script).
- [ ] Backup/restore drill and index-swap runbook.
- [ ] LRMS side: Gazettes tab consumes `/api/rag/search` for snippets and
      deep-links the PDF page.

## 12. Phased roadmap

| Phase | Scope | Exit criteria |
|---|---|---|
| 0 (done) | 44k index, FTS + filters, retrieval baseline | `eval_retrieval.py` runs on 43k |
| 1 | Postgres + pgvector, chunk table, ingestion worker | 44k re-indexed, same or better baseline |
| 2 | Dense retriever, RRF, rerank comparison | recall@10 improves on lexical; p95 < 700 ms |
| 3 | `/api/rag/search` + answer endpoint + UI | cited answers, refusal works, eval tracked |
| 4 | Scale to 500k, monthly refresh, monitoring | full-corpus ingest, p95 SLO met, costs known |
| 5 | Harden: quotas, backups, incident runbook, multi-tenant keys | production handover |

The expensive mistakes to avoid: building a vector store before the filters and
eval set are right, embedding without caching by content hash, and putting
extraction or embedding inside a web request.
