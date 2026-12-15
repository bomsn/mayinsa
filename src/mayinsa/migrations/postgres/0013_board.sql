-- 0013_board.sql
-- Additive schema stage for F4 C1 (shared task board: atomic leases, stages, capped trail).
-- Mutable operational state lives in its own fg_* tables, never as fg_memories item versions,
-- so heartbeats and stage updates never flood memory history, dedup, or search.
-- Deploy-window safe: old builds ignore these tables until upgraded.

CREATE TABLE IF NOT EXISTS fg_board (
    project_id        uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    item_no           bigint NOT NULL,
    stage             text NOT NULL DEFAULT 'open'
        CHECK (stage IN ('open', 'in_progress', 'blocked', 'done', 'dropped')),
    blocked_on        text,
    holder            text,
    claimed_at        timestamptz,
    heartbeat_at      timestamptz,
    lease_expires_at  timestamptz,
    lease_ttl_seconds integer,
    summary           text,
    updated_by_agent  text,
    updated_by_actor  text,
    updated_by_client text,
    updated_origin    text NOT NULL DEFAULT 'agent'
        CHECK (updated_origin IN ('user', 'agent', 'system')),
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (project_id, item_no)
);

CREATE INDEX IF NOT EXISTS fg_board_active
    ON fg_board (project_id, stage, updated_at DESC, item_no ASC);

CREATE INDEX IF NOT EXISTS fg_board_holder
    ON fg_board (holder, lease_expires_at)
    WHERE holder IS NOT NULL;

CREATE TABLE IF NOT EXISTS fg_board_trail (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id  uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    item_no     bigint NOT NULL,
    action      text NOT NULL
        CHECK (action IN ('claim', 'takeover', 'stage', 'release', 'note')),
    stage       text
        CHECK (stage IS NULL OR stage IN ('open', 'in_progress', 'blocked', 'done', 'dropped')),
    blocked_on  text,
    agent       text,
    actor       text,
    client      text,
    origin      text NOT NULL DEFAULT 'agent'
        CHECK (origin IN ('user', 'agent', 'system')),
    summary     text NOT NULL,
    at          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS fg_board_trail_item
    ON fg_board_trail (project_id, item_no, at DESC, id DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON fg_board, fg_board_trail TO foreground_app;
    END IF;
END $$;
