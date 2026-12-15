# Migrations

Changes to stored data ship in two stages. The new code and the data it needs land in
the same deploy, and no human has to remember a step.

| Stage | What | When it runs | Lives in |
|---|---|---|---|
| 1. Schema | Additive DDL: new tables, columns, indexes | **Before** the new code serves: on container start and in `deploy.sh` after the `pg_dump` backup | `src/mayinsa/migrations/postgres/NNNN_*.sql` |
| 2. Post-deploy | Backfills, and contract steps (drops/renames) | **After** the new app passes its health check (`deploy.sh`) | `src/mayinsa/migrations/post_deploy/mYYYY_MM_DD_*.py` |

Both stages ship inside the Python package, so a `pip`/`uvx` install can migrate from
any directory.

## Why two stages (expand / contract)

During a deploy, the old build keeps serving until the new one is healthy, and a
rollback puts it back. Both builds must work against whatever schema exists.

- **Stage 1 is additive only.** Adding a column never breaks code that doesn't know
  about it. Never `DROP`, `RENAME` or tighten a constraint in a `.sql` migration.
- **Backfills run in stage 2.** Until the new code serves, the old build keeps writing
  rows in the old shape. A backfill run earlier would leave those rows behind.
- **Removals run in stage 2, later.** A drop is a post-deploy module whose
  `precondition` defers until nothing reads the old shape. For example, it waits until
  the release that stopped reading a column has been live.

## Stage 1: schema

- Add a new numbered file, the next free number (e.g. `0015_<what>.sql`). Use `IF NOT EXISTS` where
  Postgres allows it.
- Migrations are forward-only. **Never edit an applied migration**: a checksum-drift
  guard refuses to run. Write a new file instead.
- Applying is advisory-locked, so concurrent container starts are safe.
- Run it manually with `mayinsa-migrate` (or `docker compose run --rm app
  mayinsa-migrate`). Add `--all` to include the opt-in pgvector migration.
- **Schema-level guard.** At startup the app compares the database's highest applied
  level with the highest level this build ships. A database ahead of the code means a
  newer release migrated it. On a server this is logged as a warning, not refused,
  because stage 1 is additive and refusing would turn a rollback into an outage. Local
  multi-process stores use the strict mode, which refuses.
- **Every migration that creates a table grants it to the app role.** A table created
  after `scripts/fg_role.sql` ran is otherwise invisible to the least-privilege
  `foreground_app` role. End the migration with the conditional grant used in
  `0009_deploy_migrations.sql` (a no-op when the role doesn't exist). Applied migrations
  reference both the `fg_` table prefix and `foreground_app` role, so existing grants
  remain intact across upgrades.

- **The one sanctioned stage-1 backfill.** Backfilling a column in stage 1 is allowed
  only when the same migration also creates a trigger that fills that column for every
  later write from any build, old or new. With the trigger in place, the build still
  serving and a rolled-back build can't leave rows in the old shape, so the existing rows
  can be filled in the same transaction and the column made `NOT NULL`. The code then
  never handles the half-migrated state. `0010_item_model.sql` is the example: triggers
  give every row an item number, a type kind and a default status, and `ADD COLUMN`
  holds an exclusive lock until commit so no write interleaves. Keep such backfills to
  tables a memory service keeps small, and verify invariants inside the migration
  (`RAISE EXCEPTION` aborts the whole file and the deploy).
- **What an older build still gets wrong.** Triggers fix the shape of what an older
  build *writes* (0010 also carries body, fields, status and origin across its edits,
  and strips the pre-v2 hidden rule key). They can't change what it *reads*: a rolled-back
  pre-v2 build pins proposed and retired rules, because its pinned query has no status
  filter. Roll forward rather than back once v2 data exists.
- **No server-side prepared statements** (`prepare_threshold=None` in `db.py`). A cached
  `SELECT *` plan fails with "cached plan must not change result type" once a migration
  adds a column, so a build still serving would error on those reads until restarted. A
  build from before this setting (anything older than 0010) does error during the few
  seconds between `mayinsa-migrate` and `deploy.sh` restarting the app.
- **Every ranked query ends in a unique tie-breaker** (`..., m.id`). Without one, rows
  with equal scores come back in physical order, and a migration that rewrites a table
  silently reorders results (and changes which tied rows survive a `LIMIT`).

### Stage 1 on a SQLite store

A local store (`DATABASE_URL=sqlite:///<path>`) migrates from
`src/mayinsa/migrations/sqlite/`, run by `src/mayinsa/migrate_sqlite.py` through the
same `mayinsa-migrate` command.

- **Levels are shared with Postgres for memory tables.** The SQLite baseline is level 10
  (`0010_v2_baseline.sql`): the schema 0001-0010 and that release's data steps reach,
  squashed into one file, with the global project seeded as it stands today and no GTM
  seeds. A later memory-table change ships one file per dialect with the same number
  (e.g. `0011_agent_identity.sql`, `0013_board.sql`, `0014_notes.sql`). Server-only Postgres tables that
  SQLite does not serve (`0012_agent_keys.sql`, `0015_tenant_scoping.sql`,
  `0016_account_security.sql`, `0017_hot_indexes.sql`, `0018_rls_hardening.sql`) advance
  Postgres alone (level 18) while shared migrations (`0013_board.sql`, `0014_notes.sql`) keep
  shared memory/coordination tables at parity (level 14 on SQLite).
  `tests/integration/test_schema_parity.py` holds the shared memory tables to the same
  tables, columns, nullability, unique indexes and global seed.
- **One migrator at a time.** The run holds the file's write lock (`BEGIN IMMEDIATE`) from
  reading the ledger to committing, so two clients starting at once can't both apply a
  file. Readers carry on (WAL).
- **A copy before any change.** When a migration is pending on a file that already holds
  data, the file is backed up beside itself first
  (`<name>.before-<version>-<UTC time>.bak`), read through a second connection that sees
  exactly the committed state about to change. (A backup through the connection holding
  the lock deadlocks; a backup taken before the lock could miss a write.)
- **`PRAGMA user_version`** carries the level, so `check_schema_compatible(strict=True)`
  can refuse a database a newer client migrated without reading a table.
- **No pgvector.** Embeddings are a Postgres layer; `--all` has nothing to add locally.

### Stage 2 on a SQLite store

`mayinsa-migrate --post-deploy` settles a SQLite file with the same runner and the
same report. A second runner is refused by an OS lock on `<file>.post-deploy.lock`
(the equivalent of Postgres' session advisory lock: released when the run or its
process ends). Each migration runs in its own write transaction, as on Postgres: a
failed one (or one SQLite rolls back whole, on a full disk or an I/O error) takes only
its own work with it, earlier ones stay applied, its ledger row says why, and the live
server writes between migrations. A migration that can't get the write lock within the
busy timeout fails alone and is retried on the next run.

A module says which stores it runs on with `DIALECTS = ("postgres", "sqlite")` and
branches on `ctx.dialect` where the SQL differs (`SqliteMigrationContext` takes `?` or
`:name` parameters). A module without `DIALECTS` is Postgres-only: run on a SQLite
store, it is recorded failed with that reason, never skipped. The three modules written
before the SQLite store are settled by its baseline and recorded applied with it
(`migrate_sqlite.SETTLED_BY_BASELINE`); a unit test fails on any later module that
doesn't declare SQLite.

### Both stages at a local client's start

Locally there is no deploy: every client process (`mayinsa mcp`, one per agent
session, and each CLI command) starts on its own, possibly several at once and from
different builds. So each start on a SQLite file runs both stages itself
(`local/startup.py`), under one OS lock on `<file>.startup.lock`:

1. `check_schema_compatible(strict=True)`: a file a newer client migrated is refused
   (`SchemaTooNew`, "upgrade this client"), never written in a shape this build doesn't
   know;
2. stage 1 (`migrate_sqlite.apply`, backup first);
3. stage 2 (`post_deploy.run`): a failed step is recorded and retried by the next start;
   the client still starts.

A session that is already running when a newer client upgrades the file finds out on
its next use: the store reads `PRAGMA user_version` as each read, snapshot or write
begins (a write under the write lock that a migration also takes), and a level past this
build's raises `SchemaTooNew` in words before anything is read or written. Every client
build since this check shipped is covered; one from before it has only the start check.

A client starting meanwhile waits for the lock (up to two minutes), then finds nothing
to do, so it never serves a file halfway through a data step. The stdio server answers
the handshake at once and prepares on a thread (a client gives a starting server little
time: Codex 10 s by default); a tool call waits for it (cancellably: an abandoned call
leaves nothing behind), and while preparing fails, every tool call says why and the next
one tries again (waiting up to 30 s for the lock). A Postgres store is its server's to
migrate: every local client (the stdio server and each CLI command) only checks it, and
refuses one it can't reach or that holds no Mayinsa tables, naming it without its
password.

## Stage 2: post-deploy

Each module defines:

```python
ID = "2026_10_10_backfill_item_status"     # unique, stable: the ledger key
TITLE = "Existing items get an explicit status"

def precondition(ctx):   # None -> run now; a str or Defer(reason, awaiting_person) -> wait
    if not ctx.column_exists("fg_memories", "status"):
        return "fg_memories.status does not exist yet"

def forward(ctx) -> str: # do the work, return a one-line report for the deploy log
    n = ctx.execute("UPDATE fg_memories SET status = 'open' WHERE status IS NULL AND ...")
    return f"{n} rows given a status"

def verify(ctx):         # raise if the outcome isn't what was owed
    row = ctx.fetch_one("SELECT count(*) AS n FROM fg_memories WHERE status IS NULL AND ...")
    if row["n"]:
        raise ValueError(f"{row['n']} rows still have no status")
```

Data repairs follow the same contract, and must be generic rules over the data, not
lists of production ids. Every row a repair touches gets an audit row (actor
`system:post-deploy`), and nothing is deleted. Example:
`m2026_10_05_unshare_keyless_rules.py` undoes rules that replaced unrelated rules through
the old hidden per-type key; `m2026_10_10_flatten_merge_chains.py` re-points merge links
an older write left pointing at a merged item (a repair of links, audited on the merged
item's last version).

The runner (`mayinsa-migrate --post-deploy`, implemented in `src/mayinsa/post_deploy.py`)
guarantees the following:

- **One transaction per migration.** `forward`, `verify` and the ledger row
  (`fg_deploy_migrations`) commit together. A failed `verify` rolls the data back too.
- **Idempotent and retried.** A failed or deferred migration is reconsidered on every
  run until it is `applied`, so `forward` must be safe to re-run.
- **Never breaks a deploy.** `deploy.sh` logs a failure loudly and carries on, because
  the new code is already live. The exit code is for a human or an alert.
- **No races.** Each run holds an advisory lock. A second runner reports and exits.
- **Bounded locks.** `lock_timeout` is 5 seconds, so a migration waiting on a busy table
  fails and retries instead of stalling the live product.

Commands:

```bash
mayinsa-migrate --post-deploy --dry-run          # what would run, touching nothing
mayinsa-migrate --post-deploy --release-sha SHA  # settle (what deploy.sh runs)
mayinsa-migrate --post-deploy --json             # machine-readable report
```

Without `deploy.sh` (for example plain `docker compose up`), run
`docker compose exec app mayinsa-migrate --post-deploy` once the app is up.

To see where things stand, query the ledger:
`SELECT id, status, applied_at, release_sha, detail FROM fg_deploy_migrations ORDER BY applied_at DESC;`.
