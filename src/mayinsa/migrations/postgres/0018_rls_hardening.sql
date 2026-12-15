-- 0018_rls_hardening.sql
-- Security and RLS parity hardening (server-only Postgres migration, strictly additive):
-- 1. fg_users.session_version for immediate global session/JWT invalidation on password reset/disable.
-- 2. SECURITY DEFINER fg_oldest_xact_start() so listing_start() works under SET LOCAL ROLE mayinsa_rls.
-- 3. Conditional SELECT grant + FORCE ROW LEVEL SECURITY on fg_embeddings when present.

ALTER TABLE fg_users
    ADD COLUMN IF NOT EXISTS session_version integer NOT NULL DEFAULT 1;

CREATE OR REPLACE FUNCTION fg_oldest_xact_start()
RETURNS timestamptz
LANGUAGE sql
SECURITY DEFINER
SET search_path = pg_catalog, public
AS $$
    SELECT least(
        now(),
        coalesce((
            SELECT min(xact_start)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND usename = session_user
              AND pid <> pg_backend_pid()
              AND xact_start IS NOT NULL
        ), now())
    );
$$;

REVOKE ALL ON FUNCTION fg_oldest_xact_start() FROM PUBLIC;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        GRANT EXECUTE ON FUNCTION fg_oldest_xact_start() TO mayinsa_rls;
    END IF;
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT EXECUTE ON FUNCTION fg_oldest_xact_start() TO foreground_app;
    END IF;

    IF to_regclass('public.fg_embeddings') IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
            GRANT SELECT ON fg_embeddings TO mayinsa_rls;
        END IF;
        ALTER TABLE fg_embeddings ENABLE ROW LEVEL SECURITY;
        ALTER TABLE fg_embeddings FORCE ROW LEVEL SECURITY;
        DROP POLICY IF EXISTS fg_tenant_isolation ON fg_embeddings;
        CREATE POLICY fg_tenant_isolation ON fg_embeddings
            FOR ALL
            USING (
                CASE
                    WHEN current_user = 'mayinsa_rls'
                      OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                        EXISTS (
                            SELECT 1 FROM fg_memories m
                            JOIN fg_projects p ON p.id = m.project_id
                            WHERE m.id = memory_id
                              AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                        )
                    ELSE true
                END
            )
            WITH CHECK (
                CASE
                    WHEN current_user = 'mayinsa_rls'
                      OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                        EXISTS (
                            SELECT 1 FROM fg_memories m
                            JOIN fg_projects p ON p.id = m.project_id
                            WHERE m.id = memory_id
                              AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                        )
                    ELSE true
                END
            );
    END IF;
END $$;
