-- 0012_agent_keys.sql
-- Hosted per-agent API keys (server-only, Postgres).
-- Each key carries one named agent handle and optional default project / department
-- (niche), stored only as a SHA-256 hash of the raw bearer secret.
-- Single-owner by design: keys establish agent identity and defaults, not tenant isolation.

CREATE TABLE IF NOT EXISTS fg_agent_keys (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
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

CREATE INDEX IF NOT EXISTS fg_agent_keys_active
    ON fg_agent_keys (created_at DESC, id DESC)
    WHERE revoked_at IS NULL;

CREATE INDEX IF NOT EXISTS fg_agent_keys_agent
    ON fg_agent_keys (agent, created_at DESC);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON fg_agent_keys TO foreground_app;
    END IF;
END $$;
