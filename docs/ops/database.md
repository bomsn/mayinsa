# Database operations

Mayinsa owns **only** tables prefixed `fg_`. It never reads or writes any other
table and has no foreign keys to external tables, so it can share a Postgres with
another application or run against its own. `DATABASE_URL` alone decides.

## The one that comes with it, or your own

- **Bundled (default).** `DATABASE_URL` empty in `.env`: docker-compose runs a
  `pgvector/pgvector:pg16` container and wires the app to `db:5432`. Zero coupling to
  anything else. This is the recommended setup. Its role, database, password and data
  volume come from `DB_USER`, `DB_NAME`, `DB_PASSWORD` and `DB_VOLUME` in `.env`
  (default `mayinsa`; with the role or database changed, set `DATABASE_URL` to match). They
  name existing state: a new name is a new, empty database, which is why `deploy.sh`
  writes them into `.env` once and never changes them.
- **Shared / external.** Set `DATABASE_URL` to an existing Postgres. The same migrations
  create `fg_*` there. If sharing a database with another application, give it a
  login of its own, as below.

## Least-privilege role (when sharing a DB)

The `fg_` prefix is a convention, not a security boundary. A shared superuser
connection string means a compromise of this service could touch all of the other
product's data. Run `scripts/fg_role.sql` once as a DB admin, before the service starts for the
first time. It makes the login `mayinsa_app`, which owns the tables it creates and has no
rights to anybody else's, the restricted role every request runs as, and the extensions. Then
point `DATABASE_URL` at that login:

```bash
psql "$ADMIN_DATABASE_URL" -v fg_password="$(openssl rand -hex 24)" -f scripts/fg_role.sql
# DATABASE_URL=postgresql://mayinsa_app:<fg_password>@host:5432/<db>
```

Each process of the app opens up to `2 * MAX_WORKERS` connections (20), and during a deploy
the old and the new release run side by side. So the script caps the login at
`UVICORN_WORKERS * MAX_WORKERS * 4`, 80 with the usual settings; after raising either, run
`ALTER ROLE mayinsa_app CONNECTION LIMIT <number>;`. For the bundled Postgres `deploy.sh` compares
the same number with `PG_MAX_CONNECTIONS` (100) and warns.

## Tables and extensions

- `deploy.sh` brings the tables up to the release it deploys. By hand:
  `./deploy.sh exec mayinsa-migrate`. How a change to stored data ships is in
  [upgrades.md](upgrades.md).
- The opt-in `optional_pgvector.sql` applies only with `--all` / `WITH_EMBEDDINGS=1`.
- Required extensions (additive): `pgcrypto`, `pg_trgm`, `citext` (+ `vector` when
  embeddings are on). On a shared DB where the app role can't `CREATE EXTENSION`, an
  admin should create them once; the migrations use `IF NOT EXISTS` and no-op.

## Backups

On a server, `deploy.sh` keeps three things in `backups/` for `DB_BACKUP_RETENTION` days (14):

| What | When | Good for |
|---|---|---|
| `daily-*.sql`, `pre-migrate-*.sql` | every night, and before every migration | reading or moving the content; any Postgres reads it |
| `base-*.tar.gz` | every night | the starting point of a restore |
| `log/<volume>/` | as the database writes, at most five minutes behind | reaching any minute after a base |

Every night the newest dump is restored into a scratch database and compared with the original:
tables, columns, indexes, triggers, functions, row security, policies and rights have to be the
same, and every table's row count has to lie between the counts taken before and after the
dump. A difference is written to the system log (`mayinsa-cron`). `deploy.sh --restore-test`
runs the same test now.

**The copy outside.** Backups on the server are lost with the server, so everything above also
goes to a Cloudflare R2 bucket.

1. In Cloudflare, make a private bucket only for this, such as `mayinsa-backups`. Then open **R2**,
   **Manage** next to **API Tokens**, **Create Account API token**, choose **Object Read & Write**
   and limit it to that bucket.
2. Put what Cloudflare shows into `.env` on the server:

   ```bash
   CLOUDFLARE_BACKUP_BUCKET=mayinsa-backups
   CLOUDFLARE_BACKUP_ENDPOINT=https://<account>.r2.cloudflarestorage.com
   CLOUDFLARE_BACKUP_ACCESS_KEY_ID=...
   CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY=...
   ```

3. Try it. This makes the first backup too, and says what to look at when something is wrong:

   ```bash
   ./deploy.sh connect-backups
   ```

4. Keep a copy of the four lines and the new line `BACKUP_KEY` on another computer, such as in the
   `.env` of your own checkout, which git ignores. To see all five: `grep BACKUP_ .env`.

**What `BACKUP_KEY` is for.** Backups hold everybody's memories and the server's passwords, so they
are locked before they leave. The server makes the key itself. While the server is there, it has
the key; once it is gone, your copy is the only one, and without it nobody can open the backups.
The app never gets these keys, although the rest of `.env` is handed to it.

What is in the bucket:

| Folder | What | How often |
|---|---|---|
| `base/` | the database's files, the starting point of a restore | every night |
| `log/` | what the database wrote since | every 5 minutes |
| `daily/` | the content as SQL, readable by any Postgres | every night |
| `pre-migrate/` | the same, from just before a migration | with a deploy |
| `settings/` | `.env` and `.deploy.env`, so a new server can take over | every night |

Copies older than `DB_BACKUP_RETENTION` days (14) are deleted there too, except the newest three
of each kind.
[watching.md](watching.md) covers the case that they stop arriving, and
[bad-day.md](bad-day.md) how to restore from them.

So that not even somebody who took over the server can delete them, let the bucket itself refuse
it for one day less than `DB_BACKUP_RETENTION`. On Cloudflare that is a bucket lock rule, in the
bucket's settings or with:

```bash
npx wrangler r2 bucket lock add mayinsa-backups keep-13-days "" --retention-days 13
```

Another storage that speaks S3 works with the same four lines.

The first deploy turns the log copy on and makes the first base, so there is a place to go back to
from the first day.

**The same Postgres.** The deploy writes the exact build of Postgres it found into `DB_IMAGE`
in `.env`, and stays with it, because another build can sort text differently and a base
backup holds finished indexes. To take a newer build of Postgres 16, run
`docker pull pgvector/pgvector:pg16`, put the digest it prints into `DB_IMAGE` as
`pgvector/pgvector@sha256:...`, deploy, and run
`docker compose exec db reindexdb -U mayinsa -d mayinsa` once.

- Manual dump / restore (bundled DB; the role and database are `DB_USER`/`DB_NAME` from
  `.env`, default `mayinsa`). A dump goes into a new, empty database, never over a full one:
  ```bash
  docker compose exec -T db pg_dump -U mayinsa mayinsa > backup.sql
  docker compose exec -T db createdb -U mayinsa from_backup
  docker compose exec -T db psql -U mayinsa -d from_backup -v ON_ERROR_STOP=1 < backup.sql
  ```
- On a shared/managed Postgres, rely on that host's backup cadence; a `fg_`-only dump is
  `pg_dump -t 'fg_*'`.
- A store-independent copy of your own projects (all, or some): `./deploy.sh exec
  mayinsa export > memory.jsonl`, read back with `mayinsa import` into any
  store, a local SQLite file or this server (`./deploy.sh exec mayinsa
  import - < memory.jsonl`; see the README). It holds the memory only, not accounts,
  OAuth state or hosted per-agent keys (`fg_agent_keys`): a dump is still the server's
  full backup. An import holds the projects
  it fills until it commits, so agents writing to them wait (and time out on a large
  file): run it while nothing writes, and remember that `--replace` drops what was
  written after the export.

## Inspecting / curating

Your own memory is reachable via the CLI (`./deploy.sh exec mayinsa <cmd>`):
`projects`, `list`, `search`, `get`, `forget`, etc. Hard deletes are audited in `fg_audit_log`.

On a server with accounts these commands act for one of them: the account `OPERATOR_USER_ID`
names, or the first active administrator, the same as `API_TOKEN` does. They read and write
that account's workspace and nobody else's. To keep everybody's data, use the backups above.
