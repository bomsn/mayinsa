-- 0015_tenant_scoping.sql
-- Multi-tenant data isolation on shared Postgres (Stage 1, strictly additive).
-- Adds owner_user_id to tenant roots (fg_projects, fg_agent_keys), creates per-tenant
-- project slug uniqueness (fg_projects_owner_slug_uk), backfills legacy rows if an admin
-- user already exists, and enables FORCE ROW LEVEL SECURITY across all 9 tenant tables.
-- Note: fg_projects_slug_key (global unique slug) stays until Stage 2 post-deploy
-- m2026_12_14_tenant_backfill drops it cleanly after verifying zero unowned rows remain.

ALTER TABLE fg_projects
    ADD COLUMN IF NOT EXISTS owner_user_id uuid REFERENCES fg_users(id) ON DELETE CASCADE;

ALTER TABLE fg_agent_keys
    ADD COLUMN IF NOT EXISTS owner_user_id uuid REFERENCES fg_users(id) ON DELETE CASCADE;

-- Immediately assign legacy single-tenant rows to the earliest active admin user when
-- upgrading an existing server so there is zero deploy-window visibility gap under RLS.
DO $$
DECLARE
    admin_id uuid;
BEGIN
    SELECT id INTO admin_id
    FROM fg_users
    WHERE is_admin = true AND is_active = true
    ORDER BY created_at, id
    LIMIT 1;
    IF admin_id IS NOT NULL THEN
        UPDATE fg_projects SET owner_user_id = admin_id WHERE owner_user_id IS NULL;
        UPDATE fg_agent_keys SET owner_user_id = admin_id WHERE owner_user_id IS NULL;
    END IF;
END $$;

-- Per-tenant unique slugs (NULLS NOT DISTINCT keeps single-tenant NULL rows distinct too).
CREATE UNIQUE INDEX IF NOT EXISTS fg_projects_owner_slug_uk
    ON fg_projects (owner_user_id, slug) NULLS NOT DISTINCT;

CREATE INDEX IF NOT EXISTS fg_projects_owner_idx
    ON fg_projects (owner_user_id);

CREATE INDEX IF NOT EXISTS fg_agent_keys_owner_idx
    ON fg_agent_keys (owner_user_id);

-- Restricted non-bypass-RLS role used per transaction via SET LOCAL ROLE mayinsa_rls.
-- Tenant sessions can never read fg_users, fg_oauth_state, fg_oauth_approvals, or
-- fg_audit_log (INSERT-only on fg_audit_log so writes still record audit events).
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        BEGIN
            CREATE ROLE mayinsa_rls NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE INHERIT NOBYPASSRLS;
        EXCEPTION
            WHEN insufficient_privilege THEN
                NULL;
        END;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN
        BEGIN
            EXECUTE format('GRANT mayinsa_rls TO %I', current_user);
        EXCEPTION
            WHEN insufficient_privilege THEN
                NULL;
        END;
        IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
            BEGIN
                GRANT mayinsa_rls TO foreground_app;
            EXCEPTION
                WHEN insufficient_privilege THEN
                    NULL;
            END;
        END IF;

        GRANT USAGE ON SCHEMA public TO mayinsa_rls;
        GRANT SELECT, INSERT, UPDATE, DELETE ON
            fg_projects, fg_niches, fg_types, fg_memories, fg_links,
            fg_board, fg_board_trail, fg_notes, fg_agent_keys
            TO mayinsa_rls;
        REVOKE ALL ON fg_users, fg_oauth_state, fg_oauth_approvals, fg_audit_log,
            fg_migrations, fg_deploy_migrations FROM mayinsa_rls;
        GRANT SELECT ON fg_deploy_migrations TO mayinsa_rls;
        GRANT INSERT ON fg_audit_log TO mayinsa_rls;
        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO mayinsa_rls;
    END IF;

    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'foreground_app') THEN
        GRANT SELECT, INSERT, UPDATE, DELETE ON fg_projects, fg_agent_keys TO foreground_app;
    END IF;
END $$;

-- Strict RLS policies on every tenant-owned table. Under role mayinsa_rls (or whenever
-- app.user_id is set), rows must belong to nullif(app.user_id, '')::uuid — never NULL.
ALTER TABLE fg_projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_projects FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_projects;
CREATE POLICY fg_tenant_isolation ON fg_projects
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            WHEN nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            WHEN nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            ELSE true
        END
    );

ALTER TABLE fg_agent_keys ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_agent_keys FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_agent_keys;
CREATE POLICY fg_tenant_isolation ON fg_agent_keys
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            WHEN nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            WHEN nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
            ELSE true
        END
    );

ALTER TABLE fg_niches ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_niches FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_niches;
CREATE POLICY fg_tenant_isolation ON fg_niches
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );

ALTER TABLE fg_types ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_types FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_types;
CREATE POLICY fg_tenant_isolation ON fg_types
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );

ALTER TABLE fg_memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_memories FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_memories;
CREATE POLICY fg_tenant_isolation ON fg_memories
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );

ALTER TABLE fg_links ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_links FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_links;
CREATE POLICY fg_tenant_isolation ON fg_links
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );

ALTER TABLE fg_board ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_board FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_board;
CREATE POLICY fg_tenant_isolation ON fg_board
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );

ALTER TABLE fg_board_trail ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_board_trail FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_board_trail;
CREATE POLICY fg_tenant_isolation ON fg_board_trail
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );

ALTER TABLE fg_notes ENABLE ROW LEVEL SECURITY;
ALTER TABLE fg_notes FORCE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS fg_tenant_isolation ON fg_notes;
CREATE POLICY fg_tenant_isolation ON fg_notes
    FOR ALL
    USING (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    )
    WITH CHECK (
        CASE
            WHEN current_user = 'mayinsa_rls' OR nullif(current_setting('app.user_id', true), '') IS NOT NULL THEN
                EXISTS (
                    SELECT 1 FROM fg_projects p
                    WHERE p.id = project_id
                      AND p.owner_user_id = nullif(current_setting('app.user_id', true), '')::uuid
                )
            ELSE true
        END
    );
