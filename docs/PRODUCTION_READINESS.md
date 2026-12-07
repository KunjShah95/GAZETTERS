# Production readiness review

Question: can this RAG system be pushed to production?

**Verdict: NO-GO for the RAG product; CONDITIONAL GO for a read-only search
beta.** The retrieval foundation is real and tested, but the parts that make it
"RAG" (vector index, reranker, grounded answers) are not built, and the embedding
path is not viable on CPU at this scale. Details below.

## Evidence

| Claim | Evidence |
|---|---|
| Unit tests pass | 47 portal tests (`py -m unittest portal.test_land_match portal.test_rag`) |
| Filters are the strongest signal | 44k eval: filter→BM25 precision@10 = 1.00; BM25 alone 0.07 |
| BM25 alone degrades at scale | lexical recall@10 = 0.625, MRR = 0.411, no-hit 0.21 on 43k |
| Latency is not production-grade | BM25 p95 ≈ 0.99 s; RRF p95 ≈ 2.2 s on 43k |
| Single-vector capacity is weak | LIMIT-style probe: both docs in top-10 only 4%, top-50 24% |
| Best local embedding is much better than MiniLM | EmbeddingGemma-300m: recall@10 0.4125 (Gujarati 0.4419, Latin 0.3429) on a 380-doc sample, random baseline 0.026 |
| But it cannot be ingested on CPU | EmbeddingGemma: 0.2 docs/s → 43k ≈ 60 h, 500k ≈ 29 days |
| Postgres path is unverified | No Postgres server in this environment; only a dry run (43,020 rows) |

Caveat on comparing numbers: the embedding bake-off runs over a 380-document
sample, while the BM25 numbers run over the full 43k corpus. They are not
directly comparable; the bake-off ranks models against each other, not against
BM25.

## Readiness gates

| Gate | Status | Blocker |
|---|---|---|
| Metadata filters + lexical search | PASS | — |
| Hybrid fusion | PASS (SQL-first) | post-hoc RRF is worse on faceted queries |
| Dense retrieval | FAIL | no embedding index in the live path |
| Embedding at corpus scale | FAIL | CPU-only, 0.2 docs/s (EmbeddingGemma) |
| Reranker | FAIL | not implemented |
| Grounded answers with citations | FAIL | no answer endpoint |
| Real-query evaluation set | FAIL | generated queries only |
| Latency SLO (p95 < 700 ms) | FAIL | ~1 s lexical, ~2.2 s fused |
| Postgres cutover | FAIL | untested against a live server |
| Auth / rate limiting / quotas | PARTIAL | API key exists, no rate limit |
| Monitoring, alerting, backups | FAIL | none |
| OCR for scanned gazettes | FAIL | not built |
| Security review (answer endpoint) | N/A | endpoint does not exist |

## What could ship this week

A **read-only search beta** on the existing endpoint is defensible if:

1. `GAZETTE_API_KEY` is set on both sides (LRMS and the service).
2. nginx rate-limits per key and per IP.
3. The UI labels results as search results, not answers.
4. A p95 latency alert is in place and the query token cap is enforced.
5. The unofficial-mirror disclaimer and source links stay visible.

That beta does not include generated answers. An answer endpoint without a
citation-required schema, refusal behaviour and a faithfulness eval is a
liability for legal records, not a feature.

## What must be true before the RAG product ships

1. Embeddings produced at scale: GPU host or a hosted embedding API (the
   OpenRouter key cannot do this; it has no embedding models).
2. Dense retriever wired into the harness and compared with BM25 on the same
   queries (RRF + rerank).
3. Reranker measured: recall@10 must improve by ≥5 points to justify it.
4. Answer endpoint with JSON-schema output, citations `uid#page`, and refusal
   when retrieval is empty or weak.
5. A faithfulness and citation-accuracy eval; 30–50 real queries minimum,
   300+ for production.
6. p95 < 700 ms at 44k and a documented capacity test at 500k.
7. Postgres migration executed and verified on a real server, with rollback
   drilled.
8. Monitoring (per-stage latency, error rate, spend), quotas and backups.

## Honest summary

The system is production-*shaped*: clean seams, an eval harness, idempotent
ingestion, and a tested retrieval core. It is not production-*ready*: the
embedding path is a CPU dead end, dense retrieval has never run in the live
path, and there is no answer layer to evaluate. My recommendation is to ship
the search beta, prove real query traffic, and only then fund the embedding
infrastructure.
