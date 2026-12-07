-- 002: optional dense retrieval. Apply only after 001.
-- Needs the pgvector extension on the server:
--   psql "$DATABASE_URL" -f migrations/postgres/002_pgvector.sql
--
-- Dimension is a deployment decision (1024 for BGE-M3, 768 for
-- embeddinggemma, 3072 for Gemini Embedding 2). Changing it -- or the model --
-- means re-embedding every chunk; embedding_model/embedding_dim on the row make
-- that visible instead of silent.

BEGIN;

CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS embedding vector(1024);

-- HNSW: good filtered recall at this scale (~1.2M chunks at 500k gazettes).
CREATE INDEX IF NOT EXISTS chunks_embedding_hnsw
    ON chunks USING hnsw (embedding vector_cosine_ops)
    WITH (m = 16, ef_construction = 64);

COMMIT;
