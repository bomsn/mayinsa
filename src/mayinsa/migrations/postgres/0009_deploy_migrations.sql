-- Ledger for post-deploy data migrations (stage 2; see foreground/post_deploy.py).
-- One row per migration id, overwritten on retry: it answers "where does this stand",
-- not "how many attempts". A failed or deferred row is reconsidered on the next deploy.
CREATE TABLE IF NOT EXISTS fg_deploy_migrations (
    id text PRIMARY KEY,
    status text NOT NULL CHECK (status IN ('applied', 'deferred', 'failed')),
    applied_at timestamptz NOT NULL DEFAULT now(),
    release_sha text,
    duration_ms integer NOT NULL DEFAULT 0,
    detail text NOT NULL DEFAULT ''
);

-- A table created after scripts/fg_role.sql ran is invisible to the least-privilege
-- app role until someone re-runs that script, and the runner would fail on its own
-- ledger. Grant in the migration itself, only when that role exists.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON fg_deploy_migrations TO foreground_app;
    END IF;
END $$;
