# RAG architecture review

Role: lead principal architect review of `docs/RAG_PRODUCTION_PLAN.md` and the
retrieval baseline in `portal/eval_retrieval.py`, with the recent Google
DeepMind retrieval work taken into account.

Verdict: **the shape is right, the risk is misplaced.** The plan's biggest
assumption is that dense embeddings will lift lexical recall. The strongest
recent DeepMind result says the opposite at scale: single-vector embeddings have
a hard expressiveness ceiling. Keep BM25 and filters as first-class citizens,
add a reranker before adding a vector store, and choose an embedding that gives
multi-vector or sparse output.

---

## 1. Who has been working on this at Google DeepMind

The most relevant public result for this project is **"On the Theoretical
Limitations of Embedding-Based Retrieval"** by Orion Weller, Michael Boratko,
Iftekhar Naim and Jinhyuk Lee (Google DeepMind), arXiv:2508.21038, accepted to
ICLR 2026. It introduces the **LIMIT** benchmark.

Their finding, in plain terms: a d-dimensional embedding can only express so
many distinct top-k result sets. They show empirically that even when the
embedding is optimised directly on the test set (free parameterised
embeddings), realistic simple queries hit the ceiling. State-of-the-art
embedders (GritLM, Qwen3, Promptriever and friends) reach roughly 30–54% recall
on small LIMIT settings and under 20% on larger ones, while **BM25 does not have
this ceiling**. Their conclusion is that the single-vector paradigm is the
limit, and the way forward is multi-vector, sparse, or cross-encoder
architectures.

Second relevant line: **Gemini Embedding 2** (Gemini API / Vertex AI; preview
10 March 2026, GA 22 April 2026) is DeepMind's first natively multimodal
embedder: text, images, video, audio and PDFs in one 3,072-d space, 8,192-token
input, Matryoshka representations (128–3,072 dims), $0.20/M text tokens. Its
predecessor `gemini-embedding-001` is $0.15/M at 3,072 dims with MRL. The two
models have **incompatible vector spaces**, so upgrading means re-embedding the
whole corpus.

Historical lineage worth knowing (and worth not overclaiming): **REALM**
(Google Research, 2020) started retrieval-aware pretraining; **RETRO** and
**Atlas** (DeepMind, 2022) showed retrieval during pretraining/few-shot. The
lesson for us is that retrieval quality is partly a property of the model, not
of the index. We are not training models, so the transferable lessons are the
LIMIT result and the embedding product line, not the pretraining work.

---

## 2. Review of the current approach

### What is right and should not change

1. **Filters first.** The 43k simulation is decisive: filter→BM25 gets
   precision@10 = 1.0 on faceted queries; BM25 alone gets 0.07. Metadata is the
   cheapest high-precision signal in legal text.
2. **Hybrid, not dense-only.** LIMIT independently predicts why pure dense is a
   bad bet here. RRF over BM25 + dense is the right fusion.
3. **One database until it fails.** At ~1.2M chunks for 500k gazettes, Postgres
   + pgvector is comfortably within a single instance. A dedicated vector DB is
   an operational cost with no measured benefit yet.
4. **Citations and refusal as product requirements.** For government records,
   an uncited answer is a defect, not a style choice.
5. **Evaluation before infrastructure.** The harness exists and is
   deterministic; most projects do this in the wrong order.

### What is weak or missing

1. **The plan assumes dense retrieval will close the lexical gap.** LIMIT says
   it may not, and that at 500k the gap can widen. Mitigation must be in the
   plan, not a footnote: BM25 always in the fusion, multi-vector or sparse as an
   option, reranker as the second stage.
2. **Embedding model choice is treated as an implementation detail.** It is the
   single most expensive decision in the system: it fixes the vector space, the
   dimension, the storage, the re-embedding cost and the vendor. Pin
   `model_id` + `dim` next to every vector, and treat a model change as a full
   re-index project.
3. **Gujarati is under-tested.** The query set is generated from document text,
   so it inherits the corpus's script mix. We need an explicit Gujarati-only
   slice and a mixed-script slice, because tokenisation and embedding quality
   differ sharply between them.
4. **Chunking is specified but not implemented.** The page-aware chunker in
   `portal/rag.py` is the start; the plan needs table/schedule-aware chunks
   (Docling) because gazette schedules are where exact numbers live.
5. **The evaluation set is synthetic.** Generated queries measure the pipeline,
   not real intent. Real query logs, once the endpoint is live, are the only
   fix; add them before tuning fusion weights.
6. **No failure analysis.** Reporting averages hides the queries that return
   nothing. Add per-query failure buckets (no result, wrong department, number
   mismatch, OCR garbage) to the report.
7. **Reranker absent from the roadmap's exit criteria.** It is the highest-ROI
   quality lever after filters and should be an explicit phase-2 gate.
8. **Operational gaps:** embedding version pinning, partial-index safety,
   quotas, log retention and a restore drill are listed but not owned.

### Correctness details worth fixing now

- The FTS expression in the portal is `AND` of prefixes; the eval harness uses
  `OR` for lexical spans. Keep both but label them: precision mode for user
  queries, recall mode for evaluation. Do not let the harness silently diverge
  from production.
- `bm25()` weights are duplicated in `app.py` and `rag.py`. Move them to one
  constant before they drift.
- Citations are `uid` today because chunk rows do not exist yet. Do not ship
  the answer endpoint before `uid#page` is real.

---

## 3. My take as architect

**I would not add a vector database this year. I would add a reranker and an
embedding bake-off.**

The plan is directionally correct, but it spends its complexity budget in the
wrong place. At 500k gazettes, the storage question is boring (Postgres wins
easily) and the ranking question is where the product lives. The LIMIT result
tells us that a single dense vector will not be the thing that makes retrieval
good; it will be one signal among several. Design for that:

1. **Embedding shortlist, tested on Gujarati and English:**
   - `BAAI/bge-m3` (open weights, MIT, 1024-d, 8k context, dense + sparse +
     multi-vector from one model). My default: it gives the sparse and
     multi-vector escape hatches LIMIT recommends, with no vendor lock-in.
   - `gemini-embedding-2` (managed, 3,072-d, MRL, strong multilingual, but a
     proprietary space and a full re-embed on upgrade).
   - `Qwen3-Embedding-*` (open weights, strong MTEB numbers) as the challenger.
   Run all three on the same 2k query set before spending on a 500k index.
2. **Two-stage vectors if using a MRL model**: 768-d for ANN, full dimension for
   rerank of the top 200. Cuts index memory and latency without losing final
   quality.
3. **Reranker in phase 2, not phase 5**: `bge-reranker-v2-m3` self-hosted, or
   Cohere/Jina Rerank via API. Gate: recall@10 must improve by ≥5 points or the
   complexity is not justified.
4. **Keep the SQLite FTS baseline forever** as the regression oracle. If a new
   retriever cannot beat it on the same query set, it does not ship.
5. **Add a LIMIT-style stress test at 500k**: sample pairs of documents and ask
   the retriever to return both; this is the cheapest early warning that the
   embedding dimension is saturating.
6. **Budget the re-embed, not the storage.** R2 at 320 GB is a few dollars a
   month. A model change at 500k is the expensive event; make it a deliberate
   one with a versioned `embedding_model` column and a migration runbook.

### Decision log

| Decision | Choice | Revisit when |
|---|---|---|
| Lexical retriever | SQLite FTS5 → Postgres tsvector | p95 > 300 ms or concurrent writers needed |
| Dense store | pgvector (HNSW) | filtered recall < 0.9 or p95 > 700 ms |
| Embedding | BGE-M3 default; Gemini Embedding 2 challenger | Gujarati/English bake-off result |
| Fusion | RRF (k=60) | a weighted fusion beats it on the golden set |
| Rerank | bge-reranker-v2-m3 | recall@10 gain < 5 points |
| Generation | OpenRouter, schema-validated | volume justifies self-hosting |
| Eval | harness + real logs + LIMIT stress | every release |

### Risk register

| Risk | Likelihood | Impact | Mitigation |
|---|---|---|---|
| Dense recall plateaus at 500k | High | High | BM25 always fused; sparse/multi-vector option; rerank |
| Gujarati embedding quality poor | Medium | High | Explicit Gujarati eval slice; BGE-M3 vs Gemini bake-off |
| Re-embedding cost after model change | Medium | High | Pin model+dim per vector; cache by content hash |
| FTS latency at 500k | High today | Medium | Postgres GIN, AND semantics, query cap, caching |
| OCR backlog on old scans | Medium | Medium | Separate OCR queue + quality sampling |
| Answer hallucination | Medium | High | Citation-required schema, refusal, faithfulness eval |
| Index swap exposes half a document | Low | High | Staging tables + atomic swap |
| Vendor lock-in (managed embedding) | Medium | Medium | Keep an open-weight fallback path |

---

## 4. Immediate next actions

1. Bake off BGE-M3 vs Gemini Embedding 2 vs Qwen3-Embedding on 2k gazettes,
   with Gujarati/English/mixed slices; record recall@10 and cost per 1M tokens.
2. Add the dense retriever to `portal/eval_retrieval.py` (the RRF comparison and
   the LIMIT probe are already in it).
3. Add the reranker behind a flag and measure the delta before committing.
4. Grow the golden set from real queries as soon as `/api/rag/search` sees
   traffic.
5. Rerun `--limit-test` on the vector retriever and add it to the release
   checklist.
6. Only then move the index to Postgres + pgvector for the 500k target.

## 5. Measured evidence added after this review

Ran on the 44k index (`portal/eval_report_44k_v2.json`), 120 queries:

- **SQL-first filter beats post-hoc fusion.** `hybrid` (filter in SQL, then BM25)
  gets precision@10 = 1.0 on faceted queries; `rrf` (BM25 list fused with the
  filter list afterwards) gets 0.48. RRF improves overall no-hit rate
  (0.142 vs 0.233 for BM25 alone) but lets unconstrained BM25 results compete
  with the filter list. For faceted queries, filter in the query, then fuse.
- **Gujarati is not the weak slice here.** On lexical queries, Gujarati spans
  get recall@10 = 0.72, MRR = 0.53, no-hit = 0.16; Latin spans get 0.49 / 0.24 /
  0.29. Do not assume the Gujarati embedding path is the problem without
  measuring it.
- **Capacity probe (LIMIT-style, BM25):** for two sampled documents and a
  query built from a span of each, both are in the top 10 only 4% of the time
  and in the top 50 24% of the time. BM25 has no theoretical ceiling, so this is
  a practical signal that the query construction and ranking need work before
  dense retrieval is even added. The same probe must be rerun on the vector
  retriever when it lands.
