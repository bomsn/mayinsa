-- 0001_schema.sql
-- Everything the memory service keeps, on Postgres. A later change is a file of its own after this
-- one (docs/ops/upgrades.md). The same tables on SQLite: sqlite/0001_schema.sql.

CREATE EXTENSION IF NOT EXISTS pgcrypto;   -- gen_random_uuid()
CREATE EXTENSION IF NOT EXISTS pg_trgm;    -- how alike two texts are
CREATE EXTENSION IF NOT EXISTS citext;     -- names without upper and lower case

-- ---------------------------------------------------------------------------
-- People and workspaces: a person acts, a workspace owns
-- ---------------------------------------------------------------------------

CREATE TABLE fg_users (
    id                    uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email                 citext UNIQUE NOT NULL,
    password_hash         text NOT NULL,
    name                  text,
    is_active             boolean NOT NULL DEFAULT true,
    is_admin              boolean NOT NULL DEFAULT false,
    email_verified        boolean NOT NULL DEFAULT true,
    created_at            timestamptz NOT NULL DEFAULT now(),
    updated_at            timestamptz NOT NULL DEFAULT now(),
    last_login_at         timestamptz,
    failed_login_attempts integer NOT NULL DEFAULT 0,
    locked_until          timestamptz,
    session_version       integer NOT NULL DEFAULT 1  -- counted up to end every session
);

-- Links sent by email, used once. Only a fingerprint of each is kept.
CREATE TABLE fg_account_tokens (
    token_hash text PRIMARY KEY,
    user_id    uuid NOT NULL REFERENCES fg_users(id) ON DELETE CASCADE,
    purpose    text NOT NULL CHECK (purpose IN ('verify_email', 'reset_password')),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX fg_account_tokens_user_purpose_ix
    ON fg_account_tokens (user_id, purpose, created_at DESC);
CREATE INDEX fg_account_tokens_expires_ix ON fg_account_tokens (expires_at);

CREATE TABLE fg_workspaces (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        text NOT NULL CHECK (kind IN ('personal', 'team')),
    -- whose own workspace it is. NULL on a personal one: the server has no account yet,
    -- and its first administrator takes it over with everything in it.
    personal_of uuid UNIQUE REFERENCES fg_users(id) ON DELETE CASCADE,
    created_at  timestamptz NOT NULL DEFAULT now(),
    -- the clock its dates are meant on (an IANA name); NULL: the server's
    time_zone   text,
    CHECK (kind = 'personal' OR personal_of IS NULL)
);
CREATE UNIQUE INDEX fg_workspaces_unclaimed
    ON fg_workspaces (kind) WHERE kind = 'personal' AND personal_of IS NULL;

CREATE TABLE fg_workspace_members (
    workspace_id uuid NOT NULL REFERENCES fg_workspaces(id) ON DELETE CASCADE,
    user_id      uuid NOT NULL REFERENCES fg_users(id) ON DELETE CASCADE,
    role         text NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
    joined_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (workspace_id, user_id)
);
CREATE UNIQUE INDEX fg_workspace_one_owner
    ON fg_workspace_members (workspace_id) WHERE role = 'owner';
CREATE INDEX fg_workspace_members_user ON fg_workspace_members (user_id);

-- The one workspace of a server that runs without accounts.
CREATE FUNCTION fg_servers_own_workspace() RETURNS uuid
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE
    ws uuid;
BEGIN
    INSERT INTO fg_workspaces (kind) VALUES ('personal') ON CONFLICT DO NOTHING;
    SELECT id INTO STRICT ws FROM fg_workspaces WHERE kind = 'personal' AND personal_of IS NULL;
    RETURN ws;
END $$;

-- Whose a new row is: the workspace its transaction names (db.py), or the server's own. A
-- column's default, so nothing a caller passes in decides it.
CREATE FUNCTION fg_this_workspace() RETURNS uuid
LANGUAGE sql SET search_path = pg_catalog, public AS $$
    SELECT coalesce(nullif(current_setting('app.workspace_id', true), '')::uuid,
                    fg_servers_own_workspace())
$$;

-- ---------------------------------------------------------------------------
-- What is kept: project, area, type, memory
-- ---------------------------------------------------------------------------

CREATE TABLE fg_projects (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id  uuid NOT NULL DEFAULT fg_this_workspace()
        REFERENCES fg_workspaces(id) ON DELETE CASCADE,
    -- who made it
    owner_user_id uuid DEFAULT nullif(current_setting('app.user_id', true), '')::uuid
        REFERENCES fg_users(id) ON DELETE CASCADE,
    slug          citext NOT NULL,
    title         text,
    description   text,
    metadata      jsonb NOT NULL DEFAULT '{}',
    next_item_no  bigint NOT NULL DEFAULT 1,  -- the number the next item gets: #12
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    archived_at   timestamptz
);
CREATE UNIQUE INDEX fg_projects_workspace_slug_uk ON fg_projects (workspace_id, slug);
CREATE INDEX fg_projects_owner_idx ON fg_projects (owner_user_id);

CREATE TABLE fg_niches (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id  uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    parent_id   uuid REFERENCES fg_niches(id),  -- the area above it
    slug        citext NOT NULL,                -- its whole path: gtm/reddit
    -- the paths it had before it was renamed or moved: an app set up with one still finds it
    old_paths   jsonb NOT NULL DEFAULT '[]',
    title       text,
    description text,
    metadata    jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    archived_at timestamptz,
    CONSTRAINT fg_niches_slug_uk UNIQUE (project_id, slug)
);
CREATE INDEX fg_niches_parent_ix ON fg_niches (parent_id);

CREATE TABLE fg_types (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id       uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    slug             citext NOT NULL,
    kind             text NOT NULL
        CONSTRAINT fg_types_kind_check CHECK (kind IN ('rule', 'record', 'item', 'note', 'pointer')),
    title            text,
    description      text,                 -- what belongs in it, as an app reads it
    surfacing_policy text NOT NULL DEFAULT 'on_query'
        CHECK (surfacing_policy IN ('always', 'digest', 'on_query', 'reference')),
    merge_mode       text NOT NULL DEFAULT 'log'
        CHECK (merge_mode IN ('canonical', 'log')),
    subject_keys     text[] NOT NULL DEFAULT '{}',  -- metadata fields that make the key
    priority         integer NOT NULL DEFAULT 100,  -- higher: shown first, trimmed last
    digest_n         integer NOT NULL DEFAULT 5,    -- how many of the newest a digest shows
    char_limit       integer,                       -- longer ones are refused
    content_schema   jsonb,                         -- what its fields are
    metadata         jsonb NOT NULL DEFAULT '{}',
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),
    archived_at      timestamptz,
    CONSTRAINT fg_types_slug_uk UNIQUE (project_id, slug)
);

-- A row is one version of an item, and its words never change: an edit is a new version that
-- names the one before it. It is live while expired_at is NULL.
CREATE TABLE fg_memories (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id       uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    niche_id         uuid REFERENCES fg_niches(id) ON DELETE CASCADE,  -- NULL: the whole project
    type_id          uuid NOT NULL REFERENCES fg_types(id) ON DELETE CASCADE,
    item_no          bigint NOT NULL,           -- one number for every version of an item

    title            text,                      -- NULL: nobody wrote one, the first words do
    content          text NOT NULL,
    body             text,                      -- the reason, or anything longer
    said             text,                      -- the person's own words, never searched
    subject          text,                      -- its key: one thing there and below
    metadata         jsonb NOT NULL DEFAULT '{}',
    fields           jsonb NOT NULL DEFAULT '{}',  -- typed values, apart from the key's
    status           text CHECK (status IN
        ('proposed', 'active', 'retired', 'open', 'parked', 'done', 'dropped')),
    check_on         text,                      -- the day to ask "is this still true?"
    salience         real NOT NULL DEFAULT 1.0,
    tier             text NOT NULL DEFAULT 'active' CHECK (tier IN ('active', 'reference', 'archive')),

    -- when it was true in the world, and when it was known here
    valid_from       timestamptz NOT NULL DEFAULT now(),
    valid_to         timestamptz,
    recorded_at      timestamptz NOT NULL DEFAULT now(),
    expired_at       timestamptz,
    supersedes_id    uuid REFERENCES fg_memories(id) ON DELETE SET NULL,
    superseded_by_id uuid REFERENCES fg_memories(id) ON DELETE SET NULL,
    last_touched_at  timestamptz,               -- said again without a change
    last_surfaced_at timestamptz,               -- shown in a pack; never decides anything

    dedup_hash       bytea NOT NULL,
    external_id      text,                      -- the caller's own id for it

    -- who wrote this version, and through what
    origin           text NOT NULL DEFAULT 'import'
        CHECK (origin IN ('user_verified', 'user', 'agent', 'import', 'system')),
    source           text,
    client           text,
    agent            text,
    created_by       text,
    -- filled from the transaction itself: nothing a caller can pass in
    actor_user_id    uuid DEFAULT nullif(current_setting('app.user_id', true), '')::uuid
        REFERENCES fg_users(id) ON DELETE SET NULL,
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now(),

    search_tsv       tsvector GENERATED ALWAYS AS (to_tsvector('english',
        coalesce(content, '') || ' ' || coalesce(metadata->>'topic', '') || ' '
        || coalesce(metadata->>'claim', ''))) STORED,
    -- by itself, so that it can count for less than the content
    body_tsv         tsvector GENERATED ALWAYS AS (to_tsvector('english', coalesce(body, ''))) STORED,
    embedding_status text NOT NULL DEFAULT 'none'
        CHECK (embedding_status IN ('none', 'pending', 'ready', 'failed'))
);

-- What has to be unique is so among live rows: history never stands in the way.
CREATE UNIQUE INDEX fg_dedup_live ON fg_memories (dedup_hash) WHERE expired_at IS NULL;
CREATE UNIQUE INDEX fg_extid_live ON fg_memories (project_id, type_id, external_id)
    WHERE external_id IS NOT NULL AND expired_at IS NULL;
CREATE UNIQUE INDEX fg_key_live ON fg_memories
    (type_id, subject, coalesce(niche_id, '00000000-0000-0000-0000-000000000000'::uuid))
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

-- Search: over what is in use, and over everything for whoever asks for history.
CREATE INDEX fg_trgm_active ON fg_memories USING gin (content gin_trgm_ops)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_tsv_active ON fg_memories USING gin (search_tsv)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_meta_active ON fg_memories USING gin (metadata jsonb_path_ops)
    WHERE expired_at IS NULL AND tier = 'active';
CREATE INDEX fg_trgm ON fg_memories USING gin (content gin_trgm_ops);
CREATE INDEX fg_tsv ON fg_memories USING gin (search_tsv);
CREATE INDEX fg_body_tsv ON fg_memories USING gin (body_tsv);
CREATE INDEX fg_meta ON fg_memories USING gin (metadata jsonb_path_ops);
CREATE INDEX fg_embed_pending ON fg_memories (embedding_status) WHERE embedding_status = 'pending';

-- One for every reference: without it, deleting what it points at reads the whole table.
CREATE INDEX fg_memories_type ON fg_memories (type_id);
CREATE INDEX fg_memories_niche ON fg_memories (niche_id) WHERE niche_id IS NOT NULL;
CREATE INDEX fg_supersedes ON fg_memories (supersedes_id) WHERE supersedes_id IS NOT NULL;
CREATE INDEX fg_superseded_by ON fg_memories (superseded_by_id) WHERE superseded_by_id IS NOT NULL;
CREATE INDEX fg_memories_actor ON fg_memories (actor_user_id) WHERE actor_user_id IS NOT NULL;

-- A version goes on with the number of the one it replaces; anything else is a new item.
CREATE FUNCTION fg_number_item() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF NEW.supersedes_id IS NOT NULL THEN
        SELECT item_no INTO STRICT NEW.item_no FROM fg_memories WHERE id = NEW.supersedes_id;
    ELSE
        UPDATE fg_projects SET next_item_no = next_item_no + 1 WHERE id = NEW.project_id
        RETURNING next_item_no - 1 INTO STRICT NEW.item_no;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER fg_memories_number BEFORE INSERT ON fg_memories
    FOR EACH ROW WHEN (NEW.item_no IS NULL) EXECUTE FUNCTION fg_number_item();

-- Between items, by number: a link outlives an edit, and one to an item that was erased shows
-- that there was something.
CREATE TABLE fg_links (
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
CREATE INDEX fg_links_to ON fg_links (project_id, to_item);

-- What was erased or decided, and by whom. No reference: it outlives what it is about.
CREATE TABLE fg_audit_log (
    id        bigserial PRIMARY KEY,
    memory_id uuid NOT NULL,
    action    text NOT NULL,
    actor     text,
    detail    jsonb NOT NULL DEFAULT '{}',
    at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX fg_audit_memory ON fg_audit_log (memory_id);
CREATE INDEX fg_audit_at ON fg_audit_log (at DESC);

-- ---------------------------------------------------------------------------
-- How apps get in
-- ---------------------------------------------------------------------------

-- A key of its own for an app: only its fingerprint is kept.
CREATE TABLE fg_agent_keys (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id    uuid NOT NULL REFERENCES fg_workspaces(id) ON DELETE CASCADE,
    owner_user_id   uuid REFERENCES fg_users(id) ON DELETE CASCADE,  -- for whom it acts
    agent           text NOT NULL,
    key_hash        text UNIQUE NOT NULL,
    key_prefix      text NOT NULL,
    default_project text,
    default_niche   text,
    created_by      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    last_seen_at    timestamptz,
    revoked_at      timestamptz
);
CREATE INDEX fg_agent_keys_active ON fg_agent_keys (created_at DESC, id DESC) WHERE revoked_at IS NULL;
CREATE INDEX fg_agent_keys_agent ON fg_agent_keys (agent, created_at DESC);
CREATE INDEX fg_agent_keys_of_workspace ON fg_agent_keys (workspace_id);
CREATE INDEX fg_agent_keys_owner_idx ON fg_agent_keys (owner_user_id);

-- Shared by every worker, and there after a deploy. Codes and tokens as fingerprints only.
CREATE TABLE fg_oauth_state (
    kind       text NOT NULL,
    key        text NOT NULL,
    data       jsonb NOT NULL,
    expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, key)
);
CREATE INDEX fg_oauth_expiry ON fg_oauth_state (expires_at);
-- a person's sign-ins: counted for the limit on connected apps, ended with a connection
CREATE INDEX fg_oauth_state_person ON fg_oauth_state ((data->>'sub')) WHERE kind IN ('refresh', 'code');

CREATE TABLE fg_oauth_approvals (
    user_id      uuid NOT NULL REFERENCES fg_users(id) ON DELETE CASCADE,
    client_id    text NOT NULL,
    workspace_id uuid NOT NULL REFERENCES fg_workspaces(id) ON DELETE CASCADE,
    created_at   timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, client_id)
);
CREATE INDEX fg_oauth_approvals_workspace_ix ON fg_oauth_approvals (workspace_id);

-- ---------------------------------------------------------------------------
-- How the server is doing: counts, never who, what or which memory
-- ---------------------------------------------------------------------------

CREATE TABLE fg_tool_calls (
    day   date   NOT NULL,
    tool  text   NOT NULL,
    calls bigint NOT NULL,
    PRIMARY KEY (day, tool)
);

CREATE TABLE fg_route_times (
    hour      timestamptz NOT NULL,
    route     text        NOT NULL,
    within_ms integer     NOT NULL,
    calls     bigint      NOT NULL,
    failed    bigint      NOT NULL,
    ms        bigint      NOT NULL,
    queries   bigint      NOT NULL,
    PRIMARY KEY (hour, route, within_ms)
);

CREATE TABLE fg_faults (
    hour    timestamptz NOT NULL,
    fault   text        NOT NULL,
    error   text        NOT NULL,
    place   text        NOT NULL,
    route   text        NOT NULL,
    release text        NOT NULL,
    times   bigint      NOT NULL,
    PRIMARY KEY (hour, fault, error, place, route, release)
);

-- Where each data step of a release stands (post_deploy.py): one row, written over on a retry.
CREATE TABLE fg_deploy_migrations (
    id          text PRIMARY KEY,
    status      text NOT NULL CHECK (status IN ('applied', 'deferred', 'failed')),
    applied_at  timestamptz NOT NULL DEFAULT now(),
    release_sha text,
    duration_ms integer NOT NULL DEFAULT 0,
    detail      text NOT NULL DEFAULT ''
);

-- ---------------------------------------------------------------------------
-- A new account opens its workspace
-- ---------------------------------------------------------------------------

-- The first administrator of a server that ran on its token alone takes over the server's own:
-- what was saved until then is theirs.
CREATE FUNCTION fg_open_workspace() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE
    ws uuid;
BEGIN
    IF NEW.is_admin AND NEW.is_active AND NOT EXISTS (
        SELECT 1 FROM fg_users WHERE is_admin AND is_active AND id <> NEW.id
    ) THEN
        UPDATE fg_workspaces SET personal_of = NEW.id
        WHERE kind = 'personal' AND personal_of IS NULL
        RETURNING id INTO ws;
        UPDATE fg_projects SET owner_user_id = NEW.id WHERE workspace_id = ws AND owner_user_id IS NULL;
        UPDATE fg_agent_keys SET owner_user_id = NEW.id WHERE workspace_id = ws AND owner_user_id IS NULL;
    END IF;
    IF ws IS NULL THEN
        INSERT INTO fg_workspaces (kind, personal_of) VALUES ('personal', NEW.id)
        RETURNING id INTO ws;
    END IF;
    INSERT INTO fg_workspace_members (workspace_id, user_id, role) VALUES (ws, NEW.id, 'owner');
    RETURN NULL;
END $$;
CREATE TRIGGER fg_users_workspace AFTER INSERT ON fg_users
    FOR EACH ROW EXECUTE FUNCTION fg_open_workspace();

-- ---------------------------------------------------------------------------
-- Nobody reads another workspace
-- ---------------------------------------------------------------------------
-- A caller's transaction names its workspace (app.workspace_id) and runs as mayinsa_rls, which
-- has rights to the tables of a workspace alone. One that names none is the server's own work.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        CREATE ROLE mayinsa_rls NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT NOBYPASSRLS;
    END IF;
    EXECUTE format('GRANT mayinsa_rls TO %I', current_user);
EXCEPTION WHEN insufficient_privilege THEN
    -- somebody else's database: its administrator makes the role. Until then every caller is
    -- refused (db.py), never let in without it.
    NULL;
END $$;

-- The workspaces this transaction may touch.
CREATE FUNCTION fg_reachable_workspaces(restricted boolean) RETURNS uuid[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT CASE
        WHEN nullif(current_setting('app.workspace_id', true), '') IS NOT NULL THEN
            ARRAY[nullif(current_setting('app.workspace_id', true), '')::uuid]
        WHEN restricted THEN '{}'
        ELSE ARRAY(SELECT id FROM fg_workspaces) END
$$;

-- The projects in them.
CREATE FUNCTION fg_reachable_projects() RETURNS uuid[]
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT coalesce(array_agg(id), '{}') FROM fg_projects
    WHERE workspace_id = ANY ((SELECT fg_reachable_workspaces(true))::uuid[])
$$;

-- Puts a table under that rule, by the column that says whose a row is: ``workspace_id`` or
-- ``project_id``. Every table that holds something of a workspace goes through here, those of an
-- extension too. ``rights``: what a caller may do there, NULL for nothing. Both lists are read once per statement and compared to the column by itself, so
-- a row is found through its index however many accounts there are.
CREATE FUNCTION fg_keep_apart(of_table regclass, by_column text,
                              rights text DEFAULT 'SELECT, INSERT, UPDATE, DELETE') RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    rule constant text := CASE by_column
        WHEN 'workspace_id' THEN $q$workspace_id = ANY (
            (SELECT fg_reachable_workspaces(current_user = 'mayinsa_rls'))::uuid[])$q$
        WHEN 'project_id' THEN $q$CASE WHEN current_user = 'mayinsa_rls'
            OR nullif(current_setting('app.workspace_id', true), '') IS NOT NULL THEN
            project_id = ANY ((SELECT fg_reachable_projects())::uuid[]) ELSE true END$q$
    END;
BEGIN
    IF rule IS NULL THEN
        RAISE EXCEPTION 'fg_keep_apart: % is kept apart by workspace_id or project_id, not by %',
            of_table, by_column;
    END IF;
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', of_table);
    EXECUTE format('ALTER TABLE %s FORCE ROW LEVEL SECURITY', of_table);
    EXECUTE format('CREATE POLICY fg_tenant_isolation ON %s FOR ALL USING (%s) WITH CHECK (%s)',
                   of_table, rule, rule);
    IF rights IS NOT NULL AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        EXECUTE format('GRANT %s ON %s TO mayinsa_rls', rights, of_table);
    END IF;
END $$;

SELECT fg_keep_apart('fg_projects', 'workspace_id'), fg_keep_apart('fg_agent_keys', 'workspace_id'),
       fg_keep_apart('fg_niches', 'project_id'), fg_keep_apart('fg_types', 'project_id'),
       fg_keep_apart('fg_memories', 'project_id'), fg_keep_apart('fg_links', 'project_id');

-- The clock of the workspace a transaction works in: the table itself stays closed to a caller.
CREATE FUNCTION fg_workspace_time_zone() RETURNS text
LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT time_zone FROM fg_workspaces
    WHERE id = nullif(current_setting('app.workspace_id', true), '')::uuid
$$;

-- When the oldest transaction of this service that is still open began: a listing counts what
-- was written since as changed. A caller may not see the others' transactions, only this.
CREATE FUNCTION fg_oldest_xact_start() RETURNS timestamptz
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT least(now(), coalesce((
        SELECT min(xact_start) FROM pg_stat_activity
        WHERE datname = current_database() AND usename = session_user
          AND pid <> pg_backend_pid() AND xact_start IS NOT NULL), now()))
$$;
REVOKE ALL ON FUNCTION fg_oldest_xact_start() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        GRANT USAGE ON SCHEMA public TO mayinsa_rls;
        GRANT EXECUTE ON FUNCTION fg_oldest_xact_start() TO mayinsa_rls;
        GRANT SELECT ON fg_deploy_migrations TO mayinsa_rls;
        -- it writes to the log and never reads it
        GRANT INSERT ON fg_audit_log TO mayinsa_rls;
        GRANT USAGE, SELECT ON SEQUENCE fg_audit_log_id_seq TO mayinsa_rls;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- What every server starts with: its own workspace, and in it the project whose rules hold in
-- all the others
-- ---------------------------------------------------------------------------

-- Before the project in it: a rule about rows doesn't see what its own statement has just made.
INSERT INTO fg_workspaces (kind) VALUES ('personal');

INSERT INTO fg_projects (slug, title, description) VALUES (
    'global', 'Global',
    'Cross-project memory: preferences and patterns that apply to every project, plus a default '
    'open space for anything that does not belong to one project.');

INSERT INTO fg_types (project_id, slug, kind, title, description, surfacing_policy, merge_mode,
                      subject_keys, priority, char_limit)
SELECT p.id, t.* FROM fg_projects p CROSS JOIN (VALUES
    ('preference', 'rule', 'Preference',
     'Cross-project working preference that ALWAYS applies (how the operator likes things done, '
     'house rules). Surfaces in every project. One canonical row per aspect. Body: the user''s '
     'reason, when they gave one.',
     'always', 'canonical', ARRAY['aspect'], 100, 400),
    ('pattern', 'note', 'Pattern',
     'Reusable cross-project pattern or heuristic, surfaced when a hint matches. Durable and '
     'self-contained; not tied to one project.',
     'on_query', 'log', '{}', 50, NULL),
    ('note', 'note', 'Note',
     'Default open space: any durable global fact that does not fit another type yet. Surfaced on '
     'a matching hint.',
     'on_query', 'log', '{}', 30, NULL)
) AS t WHERE p.slug = 'global';
