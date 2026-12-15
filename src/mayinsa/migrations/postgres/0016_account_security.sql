-- 0016_account_security.sql
-- Account security & public signup lifecycle (server-only, strictly additive).
-- Adds failed-login lockout tracking on fg_users and hashed single-use account tokens
-- (email verification and password reset) in fg_account_tokens.

ALTER TABLE fg_users
    ADD COLUMN IF NOT EXISTS failed_login_attempts integer NOT NULL DEFAULT 0;

ALTER TABLE fg_users
    ADD COLUMN IF NOT EXISTS locked_until timestamptz;

CREATE TABLE IF NOT EXISTS fg_account_tokens (
    token_hash text PRIMARY KEY,
    user_id    uuid NOT NULL REFERENCES fg_users(id) ON DELETE CASCADE,
    purpose    text NOT NULL CHECK (purpose IN ('verify_email', 'reset_password')),
    expires_at timestamptz NOT NULL,
    used_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS fg_account_tokens_user_purpose_ix
    ON fg_account_tokens (user_id, purpose, created_at DESC);

CREATE INDEX IF NOT EXISTS fg_account_tokens_expires_ix
    ON fg_account_tokens (expires_at);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON fg_account_tokens TO foreground_app;
    END IF;
END $$;
