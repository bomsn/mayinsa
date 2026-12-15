-- OAuth state must outlive deployments and be shared by every request worker.
-- Only SHA-256 digests of opaque codes, pending IDs and refresh tokens are stored.
CREATE TABLE IF NOT EXISTS fg_oauth_state (
    kind text NOT NULL,
    key text NOT NULL,
    data jsonb NOT NULL,
    expires_at timestamptz,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (kind, key)
);
CREATE INDEX IF NOT EXISTS fg_oauth_expiry ON fg_oauth_state(expires_at);

CREATE TABLE IF NOT EXISTS fg_oauth_approvals (
    user_id uuid NOT NULL REFERENCES fg_users(id) ON DELETE CASCADE,
    client_id text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (user_id, client_id)
);
