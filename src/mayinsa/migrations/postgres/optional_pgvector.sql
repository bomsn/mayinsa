-- optional_pgvector.sql
-- Search by meaning, for a server that turns it on (EMBEDDINGS=on). Everything else works
-- without it, and without the extension it needs.
--
-- 384 numbers is what BAAI/bge-small-en-v1.5 makes. Another model (EMBED_MODEL) that makes a
-- different count needs it changed here, before this file is applied.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE fg_embeddings (
    memory_id  uuid PRIMARY KEY REFERENCES fg_memories(id) ON DELETE CASCADE,
    model      text NOT NULL,
    embedding  vector(384) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

-- Whoever may read the memory may read this: its own rule decides, inside the question.
ALTER TABLE fg_embeddings ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_embeddings FORCE ROW LEVEL SECURITY;
CREATE POLICY fg_tenant_isolation ON fg_embeddings FOR ALL
    USING (EXISTS (SELECT 1 FROM fg_memories m WHERE m.id = memory_id))
    WITH CHECK (EXISTS (SELECT 1 FROM fg_memories m WHERE m.id = memory_id));

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        GRANT SELECT ON fg_embeddings TO mayinsa_rls;
    END IF;
END $$;
