-- 0010_v2_baseline.sql (SQLite)
-- The local store's schema at level 10: the state Postgres reaches after 0001-0010 and
-- the post-deploy steps of that release, squashed into one file. Only the core's tables:
-- accounts, OAuth and the dashboard stay Postgres-only. No GTM seeds; the global project
-- is universal infrastructure (every pack merges its rules in), so it is seeded here
-- with the type descriptions as they stand today.
--
-- Dialect notes, held to Postgres by tests/integration/test_schema_parity.py:
--   - ids are lowercase UUID text, written by the store;
--   - times are UTC ISO-8601 text with microseconds ('2026-10-10T12:00:00.123456Z'),
--     written by the store, so text order is time order (the defaults below match the
--     format at millisecond precision);
--   - JSON columns hold JSON text; text arrays (subject_keys) hold a JSON array;
--   - slugs compare case-insensitively (citext in Postgres; slugify() writes lowercase
--     ASCII, so NOCASE is exact);
--   - full-text search is the FTS5 table fg_memories_fts (summary, body), kept in step by
--     triggers; fg_memories.seq is its stable rowid (VACUUM keeps an INTEGER PRIMARY KEY).

CREATE TABLE fg_projects (
    id           text PRIMARY KEY,
    slug         text NOT NULL UNIQUE COLLATE NOCASE,
    title        text,
    description  text,
    metadata     text NOT NULL DEFAULT '{}',
    created_at   text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at   text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    archived_at  text,
    next_item_no integer NOT NULL DEFAULT 1
);

CREATE TABLE fg_niches (
    id          text PRIMARY KEY,
    project_id  text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    slug        text NOT NULL COLLATE NOCASE,
    title       text,
    description text,
    metadata    text NOT NULL DEFAULT '{}',
    created_at  text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at  text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    archived_at text,
    CONSTRAINT fg_niches_slug_uk UNIQUE (project_id, slug)
);

CREATE TABLE fg_types (
    id               text PRIMARY KEY,
    project_id       text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    slug             text NOT NULL COLLATE NOCASE,
    title            text,
    description      text,
    surfacing_policy text NOT NULL DEFAULT 'on_query'
        CHECK (surfacing_policy IN ('always', 'digest', 'on_query', 'reference')),
    merge_mode       text NOT NULL DEFAULT 'log'
        CHECK (merge_mode IN ('canonical', 'log')),
    subject_keys     text NOT NULL DEFAULT '[]',
    priority         integer NOT NULL DEFAULT 100,
    digest_n         integer NOT NULL DEFAULT 5,
    char_limit       integer,
    content_schema   text,
    metadata         text NOT NULL DEFAULT '{}',
    created_at       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    archived_at      text,
    kind             text NOT NULL CHECK (kind IN ('rule', 'record', 'item', 'note', 'pointer')),
    CONSTRAINT fg_types_slug_uk UNIQUE (project_id, slug)
);

CREATE TABLE fg_memories (
    seq              integer PRIMARY KEY,
    id               text NOT NULL UNIQUE,
    project_id       text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    niche_id         text REFERENCES fg_niches(id) ON DELETE CASCADE,
    type_id          text NOT NULL REFERENCES fg_types(id) ON DELETE CASCADE,
    subject          text,
    content          text NOT NULL,
    metadata         text NOT NULL DEFAULT '{}',
    salience         real NOT NULL DEFAULT 1.0,
    tier             text NOT NULL DEFAULT 'active'
        CHECK (tier IN ('active', 'reference', 'archive')),
    valid_from       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    valid_to         text,
    recorded_at      text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    expired_at       text,
    supersedes_id    text REFERENCES fg_memories(id) ON DELETE SET NULL,
    superseded_by_id text REFERENCES fg_memories(id) ON DELETE SET NULL,
    dedup_hash       blob NOT NULL,
    external_id      text,
    embedding_status text NOT NULL DEFAULT 'none'
        CHECK (embedding_status IN ('none', 'pending', 'ready', 'failed')),
    source           text,
    created_by       text,
    created_at       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    item_no          integer NOT NULL,
    body             text,
    fields           text NOT NULL DEFAULT '{}',
    status           text
        CHECK (status IN ('proposed', 'active', 'retired', 'open', 'parked', 'done', 'dropped')),
    origin           text NOT NULL DEFAULT 'import'
        CHECK (origin IN ('user_verified', 'user', 'agent', 'import', 'system')),
    client           text,
    last_touched_at  text,
    last_surfaced_at text
);

-- A row is live iff expired_at IS NULL; uniqueness only constrains live rows.
CREATE UNIQUE INDEX fg_dedup_live ON fg_memories (dedup_hash) WHERE expired_at IS NULL;
CREATE UNIQUE INDEX fg_extid_live ON fg_memories (project_id, type_id, external_id)
    WHERE external_id IS NOT NULL AND expired_at IS NULL;
CREATE UNIQUE INDEX fg_canon_live ON fg_memories (type_id, subject)
    WHERE subject IS NOT NULL AND expired_at IS NULL;
CREATE UNIQUE INDEX fg_item_live ON fg_memories (project_id, item_no) WHERE expired_at IS NULL;
CREATE INDEX fg_scope_live ON fg_memories (project_id, type_id, niche_id)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_digest ON fg_memories (type_id, recorded_at DESC)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_item_versions ON fg_memories (project_id, item_no);
CREATE INDEX fg_status_live ON fg_memories (project_id, type_id, status)
    WHERE expired_at IS NULL;
-- Every type's and niche's rows (catalog counts; the cascades from fg_types and
-- fg_niches, which SQLite runs as a scan of the child table without one).
CREATE INDEX fg_memories_type ON fg_memories (type_id);
CREATE INDEX fg_memories_niche ON fg_memories (niche_id);
CREATE INDEX fg_supersedes ON fg_memories (supersedes_id);
CREATE INDEX fg_superseded_by ON fg_memories (superseded_by_id);

-- Summary (the content plus the metadata topic and claim, as Postgres' search_tsv) and
-- body, ranked apart so the body can count at half weight. Accents are kept, as
-- Postgres' english configuration keeps them ('cafe' doesn't match 'café' on either).
CREATE VIRTUAL TABLE fg_memories_fts USING fts5(
    summary, body, tokenize = 'porter unicode61 remove_diacritics 0');

CREATE TRIGGER fg_memories_fts_insert AFTER INSERT ON fg_memories BEGIN
    INSERT INTO fg_memories_fts (rowid, summary, body) VALUES (
        new.seq,
        new.content || ' ' || coalesce(json_extract(new.metadata, '$.topic'), '') || ' '
            || coalesce(json_extract(new.metadata, '$.claim'), ''),
        coalesce(new.body, ''));
END;

CREATE TRIGGER fg_memories_fts_delete AFTER DELETE ON fg_memories BEGIN
    DELETE FROM fg_memories_fts WHERE rowid = old.seq;
END;

CREATE TRIGGER fg_memories_fts_update AFTER UPDATE OF content, metadata, body ON fg_memories
BEGIN
    DELETE FROM fg_memories_fts WHERE rowid = old.seq;
    INSERT INTO fg_memories_fts (rowid, summary, body) VALUES (
        new.seq,
        new.content || ' ' || coalesce(json_extract(new.metadata, '$.topic'), '') || ' '
            || coalesce(json_extract(new.metadata, '$.claim'), ''),
        coalesce(new.body, ''));
END;

-- Postgres' trigram (GIN) index, kept by the store: every trigram of a version's content
-- (core/trigram.py, pg_trgm's own rules), written when a version is inserted (content
-- never changes in place: an edit is a new version) and deleted with it. A row can
-- reach similarity 0.3 only by sharing 3/10 of the query's trigrams, so it holds one of
-- any 7/10 of them: the store reads the rarest 7/10 (by fg_trigram_counts) to find every
-- candidate without scoring the table.
CREATE TABLE fg_memory_trigrams (
    trigram text    NOT NULL,
    seq     integer NOT NULL REFERENCES fg_memories(seq) ON DELETE CASCADE,
    PRIMARY KEY (trigram, seq)
) WITHOUT ROWID;
CREATE INDEX fg_memory_trigrams_seq ON fg_memory_trigrams (seq);

-- How many versions hold each trigram (which of a query's trigrams are rare).
CREATE TABLE fg_trigram_counts (
    trigram text    PRIMARY KEY,
    n       integer NOT NULL
) WITHOUT ROWID;

CREATE TRIGGER fg_trigram_counts_insert AFTER INSERT ON fg_memory_trigrams BEGIN
    INSERT INTO fg_trigram_counts (trigram, n) VALUES (new.trigram, 1)
        ON CONFLICT (trigram) DO UPDATE SET n = n + 1;
END;

CREATE TRIGGER fg_trigram_counts_delete AFTER DELETE ON fg_memory_trigrams BEGIN
    UPDATE fg_trigram_counts SET n = n - 1 WHERE trigram = old.trigram;
END;

-- No foreign key: an audit row outlives the row it records.
CREATE TABLE fg_audit_log (
    id        integer PRIMARY KEY AUTOINCREMENT,
    memory_id text NOT NULL,
    action    text NOT NULL,
    actor     text,
    detail    text NOT NULL DEFAULT '{}',
    at        text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z')
);
CREATE INDEX fg_audit_memory ON fg_audit_log (memory_id);
CREATE INDEX fg_audit_at ON fg_audit_log (at DESC);

-- Links between items, by item number (a hard-deleted item leaves a visible tombstone).
CREATE TABLE fg_links (
    project_id text    NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    from_item  integer NOT NULL,
    to_item    integer NOT NULL,
    kind       text    NOT NULL
        CHECK (kind IN ('supersedes', 'merged_into', 'possible_dup', 'relates')),
    created_by text,
    created_at text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    PRIMARY KEY (project_id, from_item, to_item, kind),
    CHECK (from_item <> to_item)
);
CREATE INDEX fg_links_to ON fg_links (project_id, to_item);

-- The post-deploy ledger (stage 2), as in Postgres.
CREATE TABLE fg_deploy_migrations (
    id          text PRIMARY KEY,
    status      text NOT NULL CHECK (status IN ('applied', 'deferred', 'failed')),
    applied_at  text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    release_sha text,
    duration_ms integer NOT NULL DEFAULT 0,
    detail      text NOT NULL DEFAULT ''
);

-- The global project and its types (0006, with the descriptions the 2026-10-10 data
-- step gave them).
INSERT INTO fg_projects (id, slug, title, description)
VALUES (
    lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4'
        || substr(lower(hex(randomblob(2))), 2) || '-'
        || substr('89ab', 1 + (abs(random()) % 4), 1) || substr(lower(hex(randomblob(2))), 2)
        || '-' || lower(hex(randomblob(6))),
    'global', 'Global',
    'Cross-project memory: preferences and patterns that apply to every project, '
        || 'plus a default open space for anything that does not belong to one project.');

INSERT INTO fg_types
    (id, project_id, slug, kind, title, description, surfacing_policy, merge_mode,
     subject_keys, priority, digest_n, char_limit, content_schema)
SELECT lower(hex(randomblob(4))) || '-' || lower(hex(randomblob(2))) || '-4'
           || substr(lower(hex(randomblob(2))), 2) || '-'
           || substr('89ab', 1 + (abs(random()) % 4), 1)
           || substr(lower(hex(randomblob(2))), 2) || '-' || lower(hex(randomblob(6))),
       p.id, t.slug, t.kind, t.title, t.description, t.surfacing_policy, t.merge_mode,
       t.subject_keys, t.priority, t.digest_n, t.char_limit, NULL
FROM fg_projects p
CROSS JOIN (
    SELECT 'preference' AS slug, 'rule' AS kind, 'Preference' AS title,
        'Cross-project working preference that ALWAYS applies (how the operator likes '
            || 'things done, house rules). Surfaces in every project. One canonical row per '
            || 'aspect. Body: the user''s reason, when they gave one.' AS description,
        'always' AS surfacing_policy, 'canonical' AS merge_mode, '["aspect"]' AS subject_keys,
        100 AS priority, 5 AS digest_n, 400 AS char_limit
    UNION ALL
    SELECT 'pattern', 'note', 'Pattern',
        'Reusable cross-project pattern or heuristic, surfaced when a hint matches. Durable '
            || 'and self-contained; not tied to one project.',
        'on_query', 'log', '[]', 50, 5, NULL
    UNION ALL
    SELECT 'note', 'note', 'Note',
        'Default open space: any durable global fact that does not fit another type yet. '
            || 'Surfaced on a matching hint.',
        'on_query', 'log', '[]', 30, 5, NULL
) AS t
WHERE p.slug = 'global';
