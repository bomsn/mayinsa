-- 0014_notes.sql
-- F4 C2: Agent-to-agent handoff notes (additive, operational, separate from fg_memories).
-- Parity with postgres/0014_notes.sql.

CREATE TABLE fg_notes (
    id              text PRIMARY KEY,
    project_id      text NOT NULL REFERENCES fg_projects(id) ON DELETE CASCADE,
    item_no         integer,
    niche_id        text REFERENCES fg_niches(id) ON DELETE SET NULL,
    from_agent      text,
    from_actor      text,
    from_client     text,
    origin          text NOT NULL CHECK (origin IN ('user', 'agent')),
    to_agent        text,
    body            text NOT NULL,
    created_at      text NOT NULL,
    expires_at      text NOT NULL,
    acked_at        text,
    acked_by_agent  text,
    acked_by_actor  text,
    acked_origin    text CHECK (acked_origin IS NULL OR acked_origin IN ('user', 'agent'))
);

CREATE INDEX fg_notes_live
    ON fg_notes (project_id, created_at DESC, id DESC)
    WHERE acked_at IS NULL;

CREATE INDEX fg_notes_item
    ON fg_notes (project_id, item_no, created_at DESC)
    WHERE item_no IS NOT NULL;

CREATE INDEX fg_notes_sender_rate
    ON fg_notes (project_id, from_agent, created_at DESC);

CREATE INDEX fg_notes_target
    ON fg_notes (project_id, to_agent, created_at DESC)
    WHERE acked_at IS NULL AND to_agent IS NOT NULL;
