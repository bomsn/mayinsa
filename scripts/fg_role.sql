-- fg_role.sql — create a least-privilege Postgres role scoped to fg_* objects only.
--
-- WHY: while co-hosted, this service may share a Postgres database. The `fg_`
-- table prefix is an application convention, NOT a security boundary — a shared
-- superuser/owner connection string means a compromise of this service can read or
-- write other applications' data. This script grants a dedicated role privileges on
-- fg_* objects ONLY, so DATABASE_URL can point at a genuinely constrained principal.
--
-- HOW TO USE (run as a DB admin, AFTER migrations have created the fg_* tables):
--   psql "$ADMIN_DATABASE_URL" -v fg_password="$(openssl rand -hex 24)" -f scripts/fg_role.sql
-- then set this service's DATABASE_URL to:
--   postgresql://foreground_app:<fg_password>@host:5432/<db>
--
-- Extensions (pgcrypto, pg_trgm, citext, and vector if embeddings are on) require
-- elevated privileges to CREATE; an admin should ensure they exist first (the
-- migrations use CREATE EXTENSION IF NOT EXISTS, which no-ops when already present).

\set ON_ERROR_STOP on

-- 1. Role (idempotent). Password supplied via -v fg_password=...
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        EXECUTE format('CREATE ROLE foreground_app LOGIN PASSWORD %L', :'fg_password');
    END IF;
END $$;

-- Optional: cap concurrent connections from this role to protect the shared server.
ALTER ROLE foreground_app CONNECTION LIMIT 20;

-- 2. Baseline schema usage (needed to reference objects; grants NOTHING on other tables).
GRANT USAGE ON SCHEMA public TO foreground_app;

-- 3. DML on every existing fg_* table + usage on their sequences.
DO $$
DECLARE
    obj record;
BEGIN
    FOR obj IN
        SELECT tablename FROM pg_tables
        WHERE schemaname = 'public' AND tablename LIKE 'fg\_%'
    LOOP
        EXECUTE format('GRANT SELECT, INSERT, UPDATE, DELETE ON public.%I TO foreground_app', obj.tablename);
    END LOOP;
    FOR obj IN
        SELECT sequencename FROM pg_sequences
        WHERE schemaname = 'public' AND sequencename LIKE 'fg\_%'
    LOOP
        EXECUTE format('GRANT USAGE, SELECT ON SEQUENCE public.%I TO foreground_app', obj.sequencename);
    END LOOP;
END $$;

-- 4. Explicitly ensure NO access leaks to non-fg_ tables: this role was never granted
--    anything on them, and USAGE-on-schema alone does not confer table privileges.
--    (Re-run this script after adding new fg_* tables to grant on them.)
