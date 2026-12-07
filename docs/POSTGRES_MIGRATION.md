# SQLite → Postgres migration runbook

Goal: move the gazette catalogue and RAG chunks to Postgres, keeping SQLite as
the untouched rollback copy until the cutover is verified.

What is in place:

- `migrations/postgres/001_gazettes.sql` — `gazettes` + `chunks`, generated
  `tsvector` columns, GIN/B-tree indexes.
- `migrations/postgres/002_pgvector.sql` — optional `embedding vector(1024)` +
  HNSW index.
- `portal/pg_migrate.py` — idempotent SQLite → Postgres copy (upsert on `uid`).
- `portal/pg_search.py` — filtered lexical ranking, RRF fusion and optional
  dense search against the Postgres schema.

What is **not** done yet: `portal/app.py` still serves from SQLite. Its browse
endpoints use SQLite-only SQL (`gazettes_fts MATCH`, `bm25()`, `snippet()`,
`PRAGMA query_only`), so the cutover needs a live server to test each endpoint.
I will not rewrite them blind.

## Run it

```bash
# 1. schema (one Postgres, 16+)
psql "$DATABASE_URL" -f migrations/postgres/001_gazettes.sql
psql "$DATABASE_URL" -f migrations/postgres/002_pgvector.sql   # only for dense

# 2. copy (dry run first, no server needed)
py portal/pg_migrate.py --dry-run
py portal/pg_migrate.py --dsn "$DATABASE_URL"

# 3. verify
psql "$DATABASE_URL" -c "select count(*) from gazettes"
psql "$DATABASE_URL" -c "select uid, published_date, department from gazettes limit 5"
py -m portal.pg_search --query "land acquisition" --department "Revenue Department" --limit 5
```

Expected count today: **43,020** gazettes.

## Cutover checklist

- [ ] Run the copy twice; the second run must report the same count and add no
      duplicates (upsert on `uid`).
- [ ] Compare `count(*)`, `count(*) filter (where has_pdf)`, and 10 random uids
      between SQLite and Postgres.
- [ ] Run `portal/pg_search.py` against the same 120 eval queries and compare
      recall@10 with the SQLite report (`eval_report_44k_v2.json`).
- [ ] Port `app.py` endpoints one at a time behind `DATABASE_URL`, with the
      SQLite path still serving until each is verified.
- [ ] Only then stop writing SQLite. Keep `gazettes_prev.db` and a dump.

## Rollback

The SQLite database is never modified by the migration. Point the app back at
it and drop the Postgres tables if needed:

```sql
DROP TABLE IF EXISTS chunks;
DROP TABLE IF EXISTS gazettes;
```

## Notes for 5 lakh records

The schema is designed for it: `chunks` is the retrieval unit, embeddings are
versioned per row (`embedding_model`, `embedding_dim`), and HNSW handles ~1.2M
chunks on one instance. Re-running the migration after a monthly scrape is the
same idempotent command.
