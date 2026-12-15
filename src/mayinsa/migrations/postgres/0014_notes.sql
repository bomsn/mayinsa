-- 0014_notes.sql
-- F4 C2: Agent-to-agent handoff notes (additive, operational, separate from fg_memories).
-- Short, bounded, explicitly untrusted agent-origin notes addressed to an item, department,
-- and/or target agent; delivered in context() and get(#n); acked or expired; purged on item
-- hard-delete.

CREATE TABLE IF NOT EXISTS fg_notes (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    project_id      uuid NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    item_no         bigint,
    niche_id        uuid REFERENCES fg_niches(id) ON DELETE SET NULL,
    from_agent      text,
    from_actor      text,
    from_client     text,
    origin          text NOT NULL CHECK (origin IN ('user', 'agent')),
    to_agent        text,
    body            text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL,
    acked_at        timestamptz,
    acked_by_agent  text,
    acked_by_actor  text,
    acked_origin    text CHECK (acked_origin IS NULL OR acked_origin IN ('user', 'agent'))
);

CREATE INDEX IF NOT EXISTS fg_notes_live
    ON fg_notes (project_id, created_at DESC, id DESC)
    WHERE acked_at IS NULL;

CREATE INDEX IF NOT EXISTS fg_notes_item
    ON fg_notes (project_id, item_no, created_at DESC)
    WHERE item_no IS NOT NULL;

CREATE INDEX IF NOT EXISTS fg_notes_sender_rate
    ON fg_notes (project_id, from_agent, created_at DESC);

CREATE INDEX IF NOT EXISTS fg_notes_target
    ON fg_notes (project_id, to_agent, created_at DESC)
    WHERE acked_at IS NULL AND to_agent IS NOT NULL;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE fg_notes TO foreground_app;
    END IF;
END $$;
