# Database operations

Mayinsa owns **only** tables prefixed `fg_`. It never reads or writes any other
table and has no foreign keys to external tables, so it can share a Postgres with
another application or run against its own — swappable by `DATABASE_URL` alone.

## Bundled vs shared

- **Bundled (default).** `DATABASE_URL` empty in `.env` → docker-compose runs a
  `pgvector/pgvector:pg16` container and wires the app to `db:5432`. Zero coupling to
  anything else. This is the recommended setup. Its role, database, password and data
  volume come from `DB_USER`, `DB_NAME`, `DB_PASSWORD` and `DB_VOLUME` in `.env`
  (default `mayinsa`; with the first three changed, set `DATABASE_URL` to match). They
  name existing state: a new name is a new, empty database, which is why `deploy.sh`
  pins legacy database names automatically ([deploying](deploying.md#legacy-upgrades)).
- **Shared / external.** Set `DATABASE_URL` to an existing Postgres. The same migrations
  create `fg_*` there. If sharing a database with another application, isolate the DB
  principal — see below.

## Least-privilege role (when sharing a DB)

The `fg_` prefix is a convention, not a security boundary. A shared superuser
connection string means a compromise of this service could touch all of the other
product's data. Run `scripts/fg_role.sql` (as a DB admin, after migrations) to create
a `foreground_app` role granted on `fg_*` objects only, then point `DATABASE_URL` at it
(applied migrations grant table DML conditionally to that role):

```bash
psql "$ADMIN_DATABASE_URL" -v fg_password="$(openssl rand -hex 24)" -f scripts/fg_role.sql
# DATABASE_URL=postgresql://foreground_app:<fg_password>@host:5432/<db>
```

Also set a connection cap: `ALTER ROLE foreground_app CONNECTION LIMIT 20;` (the app
already caps its own worker pool via `MAX_WORKERS`).

## Migrations

- Two stages (expand/contract): additive schema SQL before the new code serves,
  ledgered post-deploy data migrations after. The full contract, including how to
  write one, is in [migrations.md](migrations.md).
- Schema SQL is applied by `deploy.sh` and again on container start (idempotent,
  advisory-locked). Manual: `docker compose run --rm app mayinsa-migrate`.
- Forward-only. Never edit an applied migration — a checksum-drift guard refuses it;
  add a new numbered file instead.
- Migrations that create an `fg_*` table grant it to `foreground_app` themselves (when
  that role exists), so the restricted role keeps working without re-running the script.
- The opt-in pgvector migration (`0002`) applies only with `--all` / `WITH_EMBEDDINGS=1`.
- Required extensions (additive): `pgcrypto`, `pg_trgm`, `citext` (+ `vector` when
  embeddings are on). On a shared DB where the app role can't `CREATE EXTENSION`, an
  admin should create them once; the migrations use `IF NOT EXISTS` and no-op.

## Backups

- `deploy.sh --backup-db` (also scheduled daily by cron and run before migrations) writes
  verified `pg_dump` snapshots to `backups/` and optionally pushes compressed copies to
  `BACKUP_S3_URI` or `BACKUP_RSYNC_TARGET`. Run `deploy.sh --restore-test` to restore the
  latest snapshot into a temporary scratch DB and verify row counts.
- Manual dump / restore (bundled DB; the role and database are `DB_USER`/`DB_NAME` from
  `.env`, default `mayinsa`):
  ```bash
  docker compose exec -T db pg_dump -U mayinsa mayinsa > backup.sql
  docker compose exec -T db psql -U mayinsa -d mayinsa < backup.sql
  ```
- On a shared/managed Postgres, rely on that host's backup cadence; a `fg_`-only dump is
  `pg_dump -t 'fg_*'`.
- A store-independent copy of the memory (every project, or some): `docker compose exec
  -T app mayinsa export > memory.jsonl`, read back with `mayinsa import` into any
  store, a local SQLite file or this server (`docker compose exec -T app mayinsa
  import - < memory.jsonl`; see the README). An export written before the rename
  (format `foreground-export`) still imports. It holds the memory only, not accounts,
  OAuth state, hosted per-agent keys (`fg_agent_keys`), or operational coordination state
  (`fg_board`, `fg_board_trail`, `fg_notes`): a dump is still the server's
  full backup. An import holds the projects
  it fills until it commits, so agents writing to them wait (and time out on a large
  file): run it while nothing writes, and remember that `--replace` drops what was
  written after the export.

## Inspecting / curating

Everything is reachable via the CLI (`docker compose run --rm app mayinsa <cmd>`) —
`projects`, `list`, `search`, `get`, `forget`, etc. Hard deletes are audited in `fg_audit_log`.
