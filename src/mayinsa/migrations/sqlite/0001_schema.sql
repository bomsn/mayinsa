-- 0001_schema.sql (SQLite)
-- Everything the memory service keeps in a file of its own: the tables of
-- postgres/0001_schema.sql, which says what each is for, without what only a server needs
-- (accounts, workspaces, keys, sign-ins, counts).
--
-- How the two differ, held together by tests/integration/test_schema_parity.py:
--   - ids are lowercase UUID text, and times UTC text with microseconds
--     ('2026-10-10T12:00:00.123456Z'), both written by the store, so the order of the text is
--     the order in time (the defaults below match that form);
--   - JSON is text, and so is a list (subject_keys);
--   - names compare without upper and lower case (NOCASE, which is exact: slugify() writes
--     lowercase ASCII);
--   - the number of an item is given by the store, which is the only one writing.

CREATE TABLE fg_projects (
    id           text PRIMARY KEY,
    slug         text NOT NULL UNIQUE COLLATE NOCASE,
    title        text,
    description  text,
    metadata     text NOT NULL DEFAULT '{}',
    next_item_no integer NOT NULL DEFAULT 1,
    created_at   text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at   text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    archived_at  text
);

CREATE TABLE fg_niches (
    id          text PRIMARY KEY,
    project_id  text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    parent_id   text REFERENCES fg_niches(id),
    slug        text NOT NULL COLLATE NOCASE,
    old_paths   text NOT NULL DEFAULT '[]',
    title       text,
    description text,
    metadata    text NOT NULL DEFAULT '{}',
    created_at  text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at  text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    archived_at text,
    CONSTRAINT fg_niches_slug_uk UNIQUE (project_id, slug)
);
CREATE INDEX fg_niches_parent_ix ON fg_niches (parent_id);

CREATE TABLE fg_types (
    id               text PRIMARY KEY,
    project_id       text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    slug             text NOT NULL COLLATE NOCASE,
    kind             text NOT NULL CHECK (kind IN ('rule', 'record', 'item', 'note', 'pointer')),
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
    CONSTRAINT fg_types_slug_uk UNIQUE (project_id, slug)
);

CREATE TABLE fg_memories (
    seq              integer PRIMARY KEY,  -- what the word indexes go by; VACUUM keeps it
    id               text NOT NULL UNIQUE,
    project_id       text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    niche_id         text REFERENCES fg_niches(id) ON DELETE CASCADE,
    type_id          text NOT NULL REFERENCES fg_types(id) ON DELETE CASCADE,
    item_no          integer NOT NULL,

    title            text,
    content          text NOT NULL,
    body             text,
    said             text,
    subject          text,
    metadata         text NOT NULL DEFAULT '{}',
    fields           text NOT NULL DEFAULT '{}',
    status           text CHECK (status IN
        ('proposed', 'active', 'retired', 'open', 'parked', 'done', 'dropped')),
    check_on         text,
    salience         real NOT NULL DEFAULT 1.0,
    tier             text NOT NULL DEFAULT 'active' CHECK (tier IN ('active', 'reference', 'archive')),

    valid_from       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    valid_to         text,
    recorded_at      text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    expired_at       text,
    supersedes_id    text REFERENCES fg_memories(id) ON DELETE SET NULL,
    superseded_by_id text REFERENCES fg_memories(id) ON DELETE SET NULL,
    last_touched_at  text,
    last_surfaced_at text,

    dedup_hash       blob NOT NULL,
    external_id      text,

    origin           text NOT NULL DEFAULT 'import'
        CHECK (origin IN ('user_verified', 'user', 'agent', 'import', 'system')),
    source           text,
    client           text,
    agent            text,
    created_by       text,
    created_at       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    updated_at       text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),

    embedding_status text NOT NULL DEFAULT 'none'
        CHECK (embedding_status IN ('none', 'pending', 'ready', 'failed'))
);

-- What has to be unique is so among live rows: history never stands in the way.
CREATE UNIQUE INDEX fg_dedup_live ON fg_memories (dedup_hash) WHERE expired_at IS NULL;
CREATE UNIQUE INDEX fg_extid_live ON fg_memories (project_id, type_id, external_id)
    WHERE external_id IS NOT NULL AND expired_at IS NULL;
CREATE UNIQUE INDEX fg_key_live ON fg_memories (type_id, subject, coalesce(niche_id, ''))
    WHERE subject IS NOT NULL AND expired_at IS NULL;
CREATE UNIQUE INDEX fg_item_live ON fg_memories (project_id, item_no) WHERE expired_at IS NULL;

CREATE INDEX fg_item_versions ON fg_memories (project_id, item_no);
CREATE INDEX fg_scope_live ON fg_memories (project_id, type_id, niche_id)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_digest ON fg_memories (type_id, recorded_at DESC)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_status_live ON fg_memories (project_id, type_id, status) WHERE expired_at IS NULL;
CREATE INDEX fg_agent_live ON fg_memories (project_id, agent, recorded_at DESC)
    WHERE expired_at IS NULL AND agent IS NOT NULL;
CREATE INDEX fg_memories_check_on ON fg_memories (project_id, check_on)
    WHERE check_on IS NOT NULL AND expired_at IS NULL;

-- One for every reference: without it, deleting what it points at reads the whole table.
CREATE INDEX fg_memories_type ON fg_memories (type_id);
CREATE INDEX fg_memories_niche ON fg_memories (niche_id);
CREATE INDEX fg_supersedes ON fg_memories (supersedes_id);
CREATE INDEX fg_superseded_by ON fg_memories (superseded_by_id);

-- The words of a memory (its content with the topic and claim, as Postgres' search_tsv), and its
-- body by itself, so that it can count for half. Accents are kept, as Postgres keeps them: 'cafe'
-- does not find 'café' on either.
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

-- Which memories hold which three letters in a row (Postgres' pg_trgm index): written by the
-- store with each version, whose content never changes in place, and deleted with it. Two texts
-- are 0.3 alike only when they share 3/10 of these, so whatever is alike holds one of any 7/10 of
-- them: the store reads the rarest 7/10 and misses nothing.
CREATE TABLE fg_memory_trigrams (
    trigram text    NOT NULL,
    seq     integer NOT NULL REFERENCES fg_memories(seq) ON DELETE CASCADE,
    PRIMARY KEY (trigram, seq)
) WITHOUT ROWID;
CREATE INDEX fg_memory_trigrams_seq ON fg_memory_trigrams (seq);

-- How many hold each: which of them are rare.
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

CREATE TABLE fg_deploy_migrations (
    id          text PRIMARY KEY,
    status      text NOT NULL CHECK (status IN ('applied', 'deferred', 'failed')),
    applied_at  text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    release_sha text,
    duration_ms integer NOT NULL DEFAULT 0,
    detail      text NOT NULL DEFAULT ''
);

-- What every store starts with: the project whose rules hold in all the others. An id is made
-- here as uuid4 makes one.
INSERT INTO fg_projects (id, slug, title, description) VALUES (
    lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || substr(hex(randomblob(2)), 2)
          || '-a' || substr(hex(randomblob(2)), 2) || '-' || hex(randomblob(6))),
    'global', 'Global',
    'Cross-project memory: preferences and patterns that apply to every project, plus a default '
    || 'open space for anything that does not belong to one project.');

INSERT INTO fg_types (id, project_id, slug, kind, title, description, surfacing_policy, merge_mode,
                      subject_keys, priority, char_limit)
SELECT lower(hex(randomblob(4)) || '-' || hex(randomblob(2)) || '-4' || substr(hex(randomblob(2)), 2)
             || '-a' || substr(hex(randomblob(2)), 2) || '-' || hex(randomblob(6))),
       p.id, t.* FROM fg_projects p CROSS JOIN (
    SELECT 'preference', 'rule', 'Preference',
        'Cross-project working preference that ALWAYS applies (how the operator likes things done, '
        || 'house rules). Surfaces in every project. One canonical row per aspect. Body: the user''s '
        || 'reason, when they gave one.',
        'always', 'canonical', '["aspect"]', 100, 400
    UNION ALL
    SELECT 'pattern', 'note', 'Pattern',
        'Reusable cross-project pattern or heuristic, surfaced when a hint matches. Durable and '
        || 'self-contained; not tied to one project.',
        'on_query', 'log', '[]', 50, NULL
    UNION ALL
    SELECT 'note', 'note', 'Note',
        'Default open space: any durable global fact that does not fit another type yet. Surfaced on '
        || 'a matching hint.',
        'on_query', 'log', '[]', 30, NULL
) AS t WHERE p.slug = 'global';
