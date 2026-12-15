-- 0010_item_model.sql
-- Data model v2: stable item numbers, kinds, lifecycle status, provenance, long-form
-- bodies, typed fields, and links between items.
--
-- Every new column is filled for every row by triggers, whichever build writes it. That
-- matters because deploy.sh applies this while the PREVIOUS build is still serving, and
-- a rollback puts that build back: it knows nothing about item numbers, and a one-off
-- backfill could not number the rows it writes afterwards. With the triggers in place,
-- existing rows are backfilled here in the same transaction (ADD COLUMN holds an ACCESS
-- EXCLUSIVE lock until commit, so no write interleaves), the columns become NOT NULL,
-- and the core never has to handle an unnumbered row. See docs/ops/migrations.md.

-- ---------------------------------------------------------------------------
-- Columns
-- ---------------------------------------------------------------------------

-- Per-project counter behind the stable '#n' item ids.
ALTER TABLE fg_projects ADD COLUMN IF NOT EXISTS next_item_no bigint NOT NULL DEFAULT 1;

-- What a type holds. surfacing_policy stays the projection a pre-v2 build understands;
-- kind is what v2 behaviour keys on ('item' types project to on_query).
ALTER TABLE fg_types ADD COLUMN IF NOT EXISTS kind text
    CHECK (kind IN ('rule', 'record', 'item', 'note', 'pointer'));

ALTER TABLE fg_memories
    -- one number per item, shared by every version of it
    ADD COLUMN IF NOT EXISTS item_no bigint,
    -- long-form rationale next to the strict one-line content (the summary)
    ADD COLUMN IF NOT EXISTS body text,
    -- typed, schema-validated values (e.g. ROI scores), kept apart from metadata so
    -- they never change a dedup key or canonical subject
    ADD COLUMN IF NOT EXISTS fields jsonb NOT NULL DEFAULT '{}',
    -- lifecycle: rules proposed/active/retired, items open/active/parked/done/dropped;
    -- NULL for kinds without one (records, notes, pointers)
    ADD COLUMN IF NOT EXISTS status text
        CHECK (status IN ('proposed', 'active', 'retired', 'open', 'parked', 'done', 'dropped')),
    -- who directed the write; rows from before v2 (and from a pre-v2 build) are 'import'
    ADD COLUMN IF NOT EXISTS origin text NOT NULL DEFAULT 'import'
        CHECK (origin IN ('user_verified', 'user', 'agent', 'import', 'system')),
    -- the client application that made the write (created_by holds the actor)
    ADD COLUMN IF NOT EXISTS client text,
    -- last re-confirmation without a new version (a dedup hit); NULL = untouched since
    -- recorded_at
    ADD COLUMN IF NOT EXISTS last_touched_at timestamptz,
    -- last time a pack surfaced it; NULL = never. Bookkeeping only, never a ranking input.
    ADD COLUMN IF NOT EXISTS last_surfaced_at timestamptz,
    -- the body is searchable at a lower weight than the summary. A separate column,
    -- because the generated search_tsv can't be altered without a drop.
    ADD COLUMN IF NOT EXISTS body_tsv tsvector
        GENERATED ALWAYS AS (to_tsvector('english', coalesce(body, ''))) STORED;

-- ---------------------------------------------------------------------------
-- Links between items (by item number, not version id: a link outlives edits, and a
-- hard-deleted item leaves the link pointing at a number with no rows -- a visible
-- tombstone, never a silent SET NULL).
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS fg_links (
    project_id uuid   NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    from_item  bigint NOT NULL,
    to_item    bigint NOT NULL,
    kind       text   NOT NULL
        CHECK (kind IN ('supersedes', 'merged_into', 'possible_dup', 'relates')),
    created_by text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, from_item, to_item, kind),
    CHECK (from_item <> to_item)
);
CREATE INDEX IF NOT EXISTS fg_links_to ON fg_links (project_id, to_item);

-- ---------------------------------------------------------------------------
-- Triggers: fill the v2 columns for writers that don't set them
-- ---------------------------------------------------------------------------

CREATE OR REPLACE FUNCTION fg_types_fill_kind() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.kind IS NULL THEN
        NEW.kind := CASE NEW.surfacing_policy
            WHEN 'always' THEN 'rule'
            WHEN 'digest' THEN 'record'
            WHEN 'reference' THEN 'pointer'
            ELSE 'note'
        END;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER fg_types_kind
    BEFORE INSERT ON fg_types
    FOR EACH ROW EXECUTE FUNCTION fg_types_fill_kind();

-- A version continues its predecessor's item; anything else is a new item numbered from
-- the project counter. A pre-v2 build inserts a new version first and links it with a
-- later UPDATE of supersedes_id, so that update re-joins it to its predecessor's item
-- (the number the insert drew is simply skipped).
CREATE OR REPLACE FUNCTION fg_memories_fill_v2() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF NEW.supersedes_id IS NOT NULL
           AND NEW.supersedes_id IS DISTINCT FROM OLD.supersedes_id THEN
            -- Only a pre-v2 build links a version after inserting it, and it knows none of
            -- the v2 columns: carry them from the predecessor, so its edit neither resets a
            -- status (a retired rule back in force, a done item reopened) nor drops a body.
            SELECT item_no, body, fields, status, origin
            INTO STRICT NEW.item_no, NEW.body, NEW.fields, NEW.status, NEW.origin
            FROM fg_memories WHERE id = NEW.supersedes_id;
        END IF;
        RETURN NEW;
    END IF;

    -- A pre-v2 build gives every keyless rule the hidden per-type key '__singleton__',
    -- so each one replaced the last, unrelated one. Stored without a key, the next
    -- keyless write from any build finds nothing to replace.
    IF NEW.subject = '__singleton__' THEN
        NEW.subject := NULL;
    END IF;
    IF NEW.item_no IS NULL AND NEW.supersedes_id IS NOT NULL THEN
        SELECT item_no INTO STRICT NEW.item_no FROM fg_memories WHERE id = NEW.supersedes_id;
    END IF;
    IF NEW.item_no IS NULL THEN
        UPDATE fg_projects SET next_item_no = next_item_no + 1
        WHERE id = NEW.project_id
        RETURNING next_item_no - 1 INTO STRICT NEW.item_no;
    END IF;
    IF NEW.status IS NULL THEN
        SELECT CASE kind WHEN 'rule' THEN 'active' WHEN 'item' THEN 'open' END
        INTO NEW.status FROM fg_types WHERE id = NEW.type_id;
    END IF;
    RETURN NEW;
END $$;

CREATE OR REPLACE TRIGGER fg_memories_v2
    BEFORE INSERT OR UPDATE OF supersedes_id ON fg_memories
    FOR EACH ROW EXECUTE FUNCTION fg_memories_fill_v2();

-- ---------------------------------------------------------------------------
-- Backfill existing rows (same transaction as the triggers above)
-- ---------------------------------------------------------------------------

UPDATE fg_types SET kind = CASE surfacing_policy
        WHEN 'always' THEN 'rule'
        WHEN 'digest' THEN 'record'
        WHEN 'reference' THEN 'pointer'
        ELSE 'note'
    END
WHERE kind IS NULL;

-- Rules written before v2 were all in force: keep every pinned set exactly as it was.
UPDATE fg_memories m SET status = 'active'
FROM fg_types t
WHERE t.id = m.type_id AND t.kind = 'rule' AND m.status IS NULL;

DO $$
DECLARE
    bad bigint;
BEGIN
    SELECT count(*) INTO bad
    FROM fg_memories c JOIN fg_memories p ON p.id = c.supersedes_id
    WHERE p.project_id <> c.project_id;
    IF bad > 0 THEN
        RAISE EXCEPTION '0010: % version link(s) cross projects; refusing to number items', bad;
    END IF;
END $$;

-- One number per version chain. Chains are numbered per project in the order they began.
-- Should a version ever have two successors, the earliest continues the item and the
-- other starts a new one, so two live rows never share a number.
WITH RECURSIVE edge AS (
    SELECT DISTINCT ON (supersedes_id) supersedes_id AS parent, id AS child
    FROM fg_memories
    WHERE supersedes_id IS NOT NULL
    ORDER BY supersedes_id, recorded_at, id
), root AS (
    SELECT m.id, row_number() OVER (PARTITION BY m.project_id ORDER BY m.recorded_at, m.id) AS n
    FROM fg_memories m
    WHERE NOT EXISTS (SELECT 1 FROM edge e WHERE e.child = m.id)
), walk AS (
    SELECT id, n FROM root
    UNION ALL
    SELECT e.child, w.n FROM walk w JOIN edge e ON e.parent = w.id
)
UPDATE fg_memories m SET item_no = w.n
FROM walk w
WHERE m.id = w.id AND m.item_no IS NULL;

UPDATE fg_projects p
SET next_item_no = coalesce((SELECT max(item_no) FROM fg_memories m WHERE m.project_id = p.id), 0) + 1;

ALTER TABLE fg_types ALTER COLUMN kind SET NOT NULL;
ALTER TABLE fg_memories ALTER COLUMN item_no SET NOT NULL;

-- ---------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------

-- '#n' resolves to exactly one live version; creating this also proves the backfill gave
-- no two live rows the same number.
CREATE UNIQUE INDEX IF NOT EXISTS fg_item_live
    ON fg_memories (project_id, item_no) WHERE expired_at IS NULL;
-- every version of an item, for history
CREATE INDEX IF NOT EXISTS fg_item_versions ON fg_memories (project_id, item_no);
-- complete, counted list/rank reads by status
CREATE INDEX IF NOT EXISTS fg_status_live
    ON fg_memories (project_id, type_id, status) WHERE expired_at IS NULL;
CREATE INDEX IF NOT EXISTS fg_body_tsv ON fg_memories USING gin (body_tsv);

-- A table created after scripts/fg_role.sql ran is invisible to the least-privilege
-- app role; grant it here, only when that role exists.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON fg_links TO foreground_app;
    END IF;
END $$;
