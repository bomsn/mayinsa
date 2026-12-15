-- 0007_users.sql
-- First-party user accounts (the SaaS foundation + the connector login gate).
-- Standard email + bcrypt password. email_verified defaults true for now; it flips to
-- false and gates login once a mail service (verification, forgot-password, magic link)
-- is added — additive, no schema change needed then.

CREATE TABLE IF NOT EXISTS fg_users (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email          citext UNIQUE NOT NULL,
    password_hash  text NOT NULL,
    name           text,
    is_active      boolean NOT NULL DEFAULT true,
    is_admin       boolean NOT NULL DEFAULT false,
    email_verified boolean NOT NULL DEFAULT true,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now(),
    last_login_at  timestamptz
);
