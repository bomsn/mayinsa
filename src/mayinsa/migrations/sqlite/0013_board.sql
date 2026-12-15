-- 0013_board.sql (SQLite)
-- Additive schema stage for F4 C1 (shared task board: atomic leases, stages, capped trail).
-- Mirrors migrations/postgres/0013_board.sql column for column (level 11 -> 13; level 12
-- is server-only Postgres fg_agent_keys).

CREATE TABLE fg_board (
    project_id        text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    item_no           integer NOT NULL,
    stage             text NOT NULL DEFAULT 'open'
        CHECK (stage IN ('open', 'in_progress', 'blocked', 'done', 'dropped')),
    blocked_on        text,
    holder            text,
    claimed_at        text,
    heartbeat_at      text,
    lease_expires_at  text,
    lease_ttl_seconds integer,
    summary           text,
    updated_by_agent  text,
    updated_by_actor  text,
    updated_by_client text,
    updated_origin    text NOT NULL DEFAULT 'agent'
        CHECK (updated_origin IN ('user', 'agent', 'system')),
    updated_at        text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z'),
    PRIMARY KEY (project_id, item_no)
);

CREATE INDEX fg_board_active
    ON fg_board (project_id, stage, updated_at DESC, item_no ASC);

CREATE INDEX fg_board_holder
    ON fg_board (holder, lease_expires_at)
    WHERE holder IS NOT NULL;

CREATE TABLE fg_board_trail (
    id          text PRIMARY KEY,
    project_id  text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    item_no     integer NOT NULL,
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
    at          text NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z')
);

CREATE INDEX fg_board_trail_item
    ON fg_board_trail (project_id, item_no, at DESC, id DESC);
