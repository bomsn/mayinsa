-- fg_role.sql: a login of its own for this service in a Postgres that other programs use too.
--
-- The `fg_` in front of a table name keeps names apart, not rights. With the administrator's
-- address in DATABASE_URL, whoever gets into this service gets into the other programs' tables
-- as well. This login owns the service's tables, which it creates itself, and has no rights to
-- anybody else's.
--
-- Run it once, as an administrator of the database, before the service starts for the first time:
--   psql "$ADMIN_DATABASE_URL" -v fg_password="$(openssl rand -hex 24)" -f scripts/fg_role.sql
-- then set this service's address to:
--   DATABASE_URL=postgresql://mayinsa_app:<fg_password>@host:5432/<db>
--
-- With EMBEDDINGS=on, also run: CREATE EXTENSION IF NOT EXISTS vector;

\set ON_ERROR_STOP on

-- psql fills in a variable outside a quoted block only, so each statement is made and then run.
-- 80 connections: two releases side by side during a deploy, 2 processes each (docs/ops/database.md).
SELECT format('CREATE ROLE mayinsa_app LOGIN PASSWORD %L CONNECTION LIMIT 80', :'fg_password')
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_app') \gexec

-- What a request runs as: no more than the tables of one workspace. Only an administrator can
-- make a role, and without this one every request is refused.
SELECT 'CREATE ROLE mayinsa_rls NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') \gexec
GRANT mayinsa_rls TO mayinsa_app;

GRANT USAGE ON SCHEMA public TO mayinsa_rls;
GRANT USAGE, CREATE ON SCHEMA public TO mayinsa_app;

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS citext;
