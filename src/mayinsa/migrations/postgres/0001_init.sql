-- 0001_init.sql
-- Base schema for foreground. Owns ONLY fg_* objects. No FKs to non-fg_ tables.
-- Deterministic, ML-free: full-text (tsvector) + trigram indexes; no vector column here
-- (pgvector is an opt-in add-on in 0002).

-- Required extensions (additive, DB-wide; safe to run on a shared Postgres).
CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS pg_trgm;    -- trigram similarity for deterministic fuzzy match
CREATE EXTENSION IF NOT EXISTS citext;     -- case-insensitive slugs

-- ---------------------------------------------------------------------------
-- Taxonomy: project -> niche -> type
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fg_projects (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    slug        citext NOT NULL UNIQUE,
    title       text,
    description text,
    metadata    jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz
);

CREATE TABLE IF NOT EXISTS fg_niches (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id  uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    slug        citext NOT NULL,
    title       text,
    description text,
    metadata    jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    CONSTRAINT fg_niches_slug_uk UNIQUE (project_id, slug)
);

CREATE TABLE IF NOT EXISTS fg_types (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id       uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    slug             citext NOT NULL,
    title            text,
    description      text,                 -- routing key: what belongs in this type
    surfacing_policy text NOT NULL DEFAULT 'on_query'
        CHECK (surfacing_policy IN ('always', 'digest', 'on_query', 'reference')),
    merge_mode       text NOT NULL DEFAULT 'log'
        CHECK (merge_mode IN ('canonical', 'log')),
    subject_keys     text[] NOT NULL DEFAULT '{}',  -- metadata fields forming the canonical key
    priority         int  NOT NULL DEFAULT 100,     -- higher = surfaced first / trimmed last
    digest_n         int  NOT NULL DEFAULT 5,       -- rolling window for policy=digest
    char_limit       int,                           -- per-item cap for policy=always (reject on overflow)
    content_schema   jsonb,                         -- optional field hints for structured types
    metadata         jsonb NOT NULL DEFAULT '{}',
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    archived_at      timestamptz,
    CONSTRAINT fg_types_slug_uk UNIQUE (project_id, slug)
);

-- ---------------------------------------------------------------------------
-- Memories (the durable, bi-temporal, self-superseding records)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fg_memories (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id    uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    niche_id      uuid REFERENCES fg_niches(id) ON DELETE CASCADE,   -- NULL = project-wide
    type_id       uuid NOT NULL REFERENCES fg_types(id) ON DELETE CASCADE,

    subject       text,                      -- canonical key value (merge_mode = canonical)
    content       text NOT NULL,             -- clean atomic fact / rendered one-liner
    metadata      jsonb NOT NULL DEFAULT '{}',
    salience      real NOT NULL DEFAULT 1.0, -- bumped on dedup re-hit; ranking input
    tier          text NOT NULL DEFAULT 'active'
        CHECK (tier IN ('active', 'reference', 'archive')),

    -- bi-temporal validity (world time vs system time), modeled on Zep/Graphiti
    valid_from    timestamptz NOT NULL DEFAULT now(),  -- world/event time begins
    valid_to      timestamptz,                         -- world/event time ends (NULL = still true)
    recorded_at   timestamptz NOT NULL DEFAULT now(),  -- system/transaction time recorded
    expired_at    timestamptz,                         -- system/transaction time invalidated (NULL = live)
    supersedes_id    uuid REFERENCES fg_memories(id) ON DELETE SET NULL,
    superseded_by_id uuid REFERENCES fg_memories(id) ON DELETE SET NULL,

    -- dedup / idempotency
    dedup_hash    bytea NOT NULL,            -- sha256(normalized content or subject key)
    external_id   text,                      -- caller-owned id for idempotent upsert

    -- deterministic relevance (no ML)
    search_tsv    tsvector GENERATED ALWAYS AS (
                      to_tsvector('english',
                          coalesce(content, '') || ' ' ||
                          coalesce(metadata->>'topic', '') || ' ' ||
                          coalesce(metadata->>'claim', ''))
                  ) STORED,
    embedding_status text NOT NULL DEFAULT 'none'
        CHECK (embedding_status IN ('none', 'pending', 'ready', 'failed')),

    source        text,                      -- mcp | api | cli | importer
    created_by    text,                      -- agent/user tag; NEVER a secret
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);

-- A row is "live" iff expired_at IS NULL. Dedup/uniqueness only constrains live rows,
-- so superseded history never blocks a new write.
CREATE UNIQUE INDEX IF NOT EXISTS fg_dedup_live
    ON fg_memories (dedup_hash) WHERE expired_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS fg_extid_live
    ON fg_memories (project_id, type_id, external_id)
    WHERE external_id IS NOT NULL AND expired_at IS NULL;
CREATE UNIQUE INDEX IF NOT EXISTS fg_canon_live
    ON fg_memories (type_id, subject)
    WHERE subject IS NOT NULL AND expired_at IS NULL;   -- one live canonical per subject

-- Scope scans for the push path (pinned / digest). Partial on live+active rows.
CREATE INDEX IF NOT EXISTS fg_scope_live
    ON fg_memories (project_id, type_id, niche_id)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX IF NOT EXISTS fg_digest
    ON fg_memories (type_id, recorded_at DESC)
    WHERE expired_at IS NULL AND tier = 'active';

-- Deterministic relevance indexes.
CREATE INDEX IF NOT EXISTS fg_trgm ON fg_memories USING gin (content gin_trgm_ops);
CREATE INDEX IF NOT EXISTS fg_tsv  ON fg_memories USING gin (search_tsv);
CREATE INDEX IF NOT EXISTS fg_meta ON fg_memories USING gin (metadata jsonb_path_ops);
CREATE INDEX IF NOT EXISTS fg_embed_pending
    ON fg_memories (embedding_status) WHERE embedding_status = 'pending';
