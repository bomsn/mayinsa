-- 0002_pgvector.sql
-- OPT-IN semantic layer. Only apply this migration when FG_EMBEDDINGS=on.
-- The base install (0001) is fully functional without it: deterministic pg_trgm +
-- full-text serve the on_query tail and drift detection. This migration adds a
-- separate fg_embeddings table so the base schema never requires the vector
-- extension and the core never loads an ML dependency.
--
-- NOTE: fg_embeddings.embedding dimensionality is fixed at the vector() type level.
-- Default 384 matches BAAI/bge-small-en-v1.5. If you change FG_EMBED_MODEL to a
-- different dimensionality, edit vector(384) below before applying.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE IF NOT EXISTS fg_embeddings (
    memory_id  uuid PRIMARY KEY REFERENCES fg_memories(id) ON DELETE CASCADE,
    model      text NOT NULL,
    embedding  vector(384) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS fg_emb_hnsw
    ON fg_embeddings USING hnsw (embedding vector_cosine_ops);
