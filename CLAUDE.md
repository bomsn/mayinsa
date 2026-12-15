# CLAUDE.md — Mayinsa

Standalone, cloud-hosted **memory service for AI agents**, named **Mayinsa** (mayinsa.com;
repo: github.com/bomsn/mayinsa).
Every public name comes from `src/mayinsa/names.py`: never type the product's name where
that module can supply it. Reached over **MCP** (primary), **HTTP API**, and **CLI**
over one shared deterministic core. Read [README.md](README.md) for the full what/why and
[docs/](docs/README.md) for operating docs. This file is the orientation an agent needs to
change code here safely.

## Non-negotiable invariants (breaking these is a design regression, not a style nit)

1. **No LLM in the read or write path.** All intelligence is structural/deterministic
   (taxonomy + per-type surfacing policy + rule-based dedup/supersession + Postgres text
   relevance). Embeddings are an **opt-in** layer only (`EMBEDDINGS=on`), never in the
   default path. Do not add an AI call to `context`/`remember`/`update`/`search_memory`.
2. **`fg_` prefix, always.** Every table uses the `fg_` prefix. The service **never
   reads or writes any other table** and has **no FKs to external tables**, so it can
   share a Postgres instance safely.
3. **Standalone / relocatable.** Zero reverse dependency on any external application, and
   no other product's settings file is ever read. Settings carry no prefix (`DATABASE_URL`,
   `DOMAIN`, ...). A server reads process env > its own `.env` (non-empty; `ENV_FILE`
   names another); a local client reads `<data dir>/config.env` (never the working
   folder's `.env`) BEFORE the environment, whose unprefixed names often belong to other
   programs (a dev shell's `DATABASE_URL`). Only the shell-facing settings carry thearry the
   product's name (`names.DATA_DIR_ENV`, `names.PROJECT_ENV`). Don't hardcode paths,
   creds, a domain or the product's name.
4. **Push, not pull.** `context()` is the product — it assembles and pushes a compact router
   pack. Rules in force (`pinned`) have their own caps, one for the project's rules
   (`PINNED_MAX_RULES`/`_CHARS`) and one for global rules (`PINNED_GLOBAL_MAX_*`),
   and never share the token budget, which belongs to records and matches, so nothing
   starves anything else; every rule a cap holds back is named in a hint (`#n`, type,
   start of its text while the labels fit 1,500 characters, past that by `#n`), never
   silently dropped. Don't turn it into a search box.
5. **Postgres multi-tenant RLS + local SQLite single-workspace.** On Postgres (`0015`–`0018`),
   tenant tables carry `FORCE ROW LEVEL SECURITY` scoped by `app.user_id` under the
   restricted `mayinsa_rls` role (and fail closed if ungranted); local SQLite stays
   single-workspace by design. Do not bypass `db.tx()` / `db.snapshot()` / `db.cursor()`
   or alter `mayinsa_rls` scoping. See [docs/security.md](docs/security.md).
6. **`deploy.sh` is the only supported deploy path** (self-provisioning: git sync, nginx,
   Let's Encrypt, tokens). `nginx/reference.conf` is REFERENCE ONLY — don't tell anyone to
   copy it. Never weaken the fail-closed boot guard or the edge denylist. A server deployed
   before the rename is carried over by `scripts/deploy_adopt.sh` (its `.env` keys, its
   bundled database's volume/role/name pinned, its old vhost retired); a deploy never
   moves the checkout path, the domain or the database's names.

## Commands (Windows dev host — this repo lives on Windows, deploys to Linux)

Use the project venv explicitly; the system Python has no deps:

```bash
.venv/Scripts/python.exe -m pytest                 # full suite, on both stores (Postgres skips when none runs)
.venv/Scripts/python.exe -m pytest tests/unit       # unit only — no DB, no ML deps (proves core is embedding-free)
.venv/Scripts/python.exe -m pytest tests/integration/test_oauth.py   # one file
.venv/Scripts/python.exe -m pytest tests/scenarios   # agent-workflow scenarios + scoreboard
```

- **Scenario suite** (`tests/scenarios/`): real agent workflows as exact, seeded checks,
  driven only through `adapter.py` (real `tools/call` requests at `/mcp`, reading the text
  answers the way an agent does) and graded by `oracle.py`
  (direct SQL). `baseline.json` lists known gaps as strict xfail: when a capability
  lands, update `adapter.py` to use it and DELETE its baseline entry. Never add an entry
  for a scenario that passed, and never edit a scenario's ground truth to make it pass.
- Unit tests must stay DB-free and ML-free. Integration tests need a real Postgres and a
  database whose name ends in `_test` (`TEST_DATABASE_URL`; anything else is refused,
  created on first use).
- CLI entrypoints: `mayinsa` (Typer), `mayinsa-migrate` (schema stage;
  `--post-deploy` for the ledgered data stage). Local run: `mayinsa serve`. Local mode
  (stdio, a SQLite file in the data dir): `mayinsa mcp`, `mayinsa bind <project>`,
  `mayinsa doctor`. Backup and moves between stores: `mayinsa export -o f.jsonl`,
  `mayinsa import f.jsonl [--dry-run] [--replace]` (an export written before the rename,
  format `foreground-export`, still imports); for review in pull requests:
  `mayinsa export --markdown memory [--check]`.
- Deploy (on the Linux server, not here): `./deploy.sh`.
- Dependencies: the image installs `.[server]` with `-c constraints.txt` (the exact
  versions the suite ran against). After any dependency change, run
  `scripts/freeze_constraints.py` from the venv, run the suite, and commit
  `constraints.txt`; `tests/unit/test_constraints.py` fails when it is stale. Prove an
  install in a throwaway container, never the project venv: build the wheel there
  (`pip wheel --no-deps`) and install it per extra (the Docker engine is in WSL: bind
  mounts take `/mnt/c/...` paths).

## Where things live

```
src/mayinsa/
  config.py        env loader + relocatability contract (never mutates os.environ)
  db.py            psycopg3 thread-local conns + per-conn timeouts; migrate.py (advisory-lock runner)
  identity.py      the server-side caller (contextvar set by BearerAuthMiddleware, stdio
                   _LocalSession, or local hook) -> created_by/actor, client, agent,
                   default_niche, default_project
  post_deploy.py   ledgered post-deploy data-migration runner (stage 2)
  core/            decisions (no SQL): merge (write judge, similar candidates) · pack (context
                   assembly) · trigram (pg_trgm in Python) · kinds (kinds, statuses, ROI fields) ·
                   refs (#n / id -> live item; apply_default_project) · items (list, rank, search, get: complete,
                   counted, token-budget pages) · proposals (weekly proposals digest over
                   get_store(): proposed rules grouped by department then agent + read-only
                   decisions and dead ends) · board (shared coordination whiteboard: atomic
                   leases, stages, blockers, capped trail over mutable fg_board tables) ·
                   notes (agent-to-agent handoff notes: bounded, rate-limited, untrusted-data
                   framed over operational fg_notes) ·
                   render (the compact text agents read; every
                   budget is measured on it) · hygiene dedup budget ranking · orchestration:
                   memories surfacing recall taxonomy gtm service · transfer (export/import:
                   one JSONL file, any store to any store) · markdown (the export as files,
                   a pure function of transfer's records) · server-only SQL: accounts
                   agent_keys oauth_state browser
  presets/         starting taxonomies as data (default, gtm): types, niches, and the
                   domain reads the core must not hardcode (claim types, drift hint,
                   decision_types, dead_end_types)
  store/           the storage seam: base.py (Store/ReadTx/WriteTx protocol) · postgres.py (the
                   server store's SQL) · sqlite.py (the local store: one file, same protocol)
                   · sql.py (fragments both dialects share); DATABASE_URL picks one
  migrate_sqlite.py  stage 1 for a SQLite file (write-locked, backed up first, user_version)
  names.py         public names (app, display name, binding file, data-dir files, the two
                   shell-facing env vars, former names still read): the rename's one place
  oslock.py        cross-process OS file lock (released when its holder dies)
  extras.py        optional installs: `need(module, extra, what)` imports one or says which extra
  local/           local mode: paths (data dir; synced/network/WSL places) · binding (folder ->
                   project) · startup (both migration stages under one lock) · doctor ·
                   calls (the tool-call log: counts per call, never memory text) · hook
                   (`hook session-start`: the session pack for a client's SessionStart
                   hook with bounded coordination state that yields before rules; `hook check`:
                   optional zero-noise UserPromptSubmit/PostToolUse coordination check; strictly
                   read-only on leases/handoffs, exit 0, 5 s deadline, optional `--agent`/`--niche`) · install
                   (`install claude-code|codex`: the server entry and the hook in the
                   client's own files, both started with `--data-dir` (that folder alone
                   then decides the store) and optional `--agent`/`--niche` (checked for
                   server/hook agreement); only its own entries (exactly its own argv), a
                   private copy kept, TOML edited by line and re-parsed; never writes trust)
  relevance/       Postgres text ranking: pg_text (default, no ML) · pgvector + embedder (opt-in)
  interfaces/      mcp_server · mcp_stdio (`mayinsa mcp`, local) · http_api (mounts MCP at
                   /mcp, holds BearerAuthMiddleware) · cli · oauth
  workers/         embed_worker · compactor
  importer/        content_ledger
  migrations/      postgres/ 0001 base · 0002 pgvector · 0003 GTM seed · 0004 audit · 0005/0006 seeds
                   · 0007 users · 0008 oauth state · 0009 deploy ledger · 0010 item model (stable
                   #n item numbers, kinds, status, origin, body, links) · 0011 agent identity
                   (`fg_memories.agent`, `fg_agent_live`) · 0012 hosted per-agent keys
                   (`fg_agent_keys`, server-only) · 0013 coordination board (`fg_board`,
                   `fg_board_trail`) · 0014 handoff notes (`fg_notes`) · 0015 tenant scoping
                   (`owner_user_id`, `mayinsa_rls` RLS) · 0016 account security (`fg_account_tokens`,
                   lockout) · 0017 partial active GIN indexes · 0018 RLS hardening
                   (`session_version`, `fg_oldest_xact_start()`); sqlite/ 0010 v2 baseline
                   · 0011 agent identity · 0013 coordination board · 0014 handoff notes (level 14
                   on SQLite, level 18 on Postgres); post_deploy/ data steps
```

- **SQL lives in `store/`, decisions live in `core/`.** Core modules reach the database only
  through `get_store()` (enforced by `tests/unit/test_storage_seam.py`); the server-only
  modules (accounts, agent_keys, oauth_state, browser) are the listed exceptions. Similarity thresholds
  are scored in Python (`core/trigram.py`, held to pg_trgm by a parity test); SQL only
  prefilters. This is what lets the SQLite store behave identically.
- **Two stores, one behaviour.** Every service-level test runs on Postgres and on a fresh
  SQLite file (the `db` fixture is parametrized; `tests/integration/test_store_parity.py` compares the
  rendered reads byte for byte). A test's own SQL goes through `tests/sql.py` (Postgres
  spelling; refused when it can't mean the same on SQLite); a test of a Postgres-only
  feature says `postgres_only`, and its SQLite twin `sqlite_only`. Store-side rules SQLite
  can't keep in SQL live in `store/sqlite.py`, mirroring Postgres: item numbers and
  default status (Postgres' 0010 trigger), one write lock (`BEGIN IMMEDIATE` for every
  write, so no `FOR UPDATE`), times as fixed-width UTC text written by the store (one per
  transaction, read after the lock), JSON in jsonb's key order, FTS5 for full text, and
  a trigram index the store writes with each version (`fg_memory_trigrams`; exact prefix
  filtering finds every row pg_trgm's `%` admits; it stays exact only because a
  version's content is never updated in place, which a unit test enforces). Slugs
  sort in byte order on both (`COLLATE "C"` in Postgres; a locale reorders `-` and `/`).
  JSON numbers are spelled as jsonb prints them (`store/sqlite.to_json`: `1e16` an
  integer, no `-0.0`), and a write takes that form before anything is computed from it
  (`hygiene.as_stored`, after `hygiene.json_problem` refuses NaN and infinities), so a
  key or dedup basis means the same on either store and after a move.
- **Server features need Postgres.** `Settings.uses_sqlite` is the one switch: on a SQLite
  file the app mounts no dashboard or OAuth routes and accepts only the static token,
  and `db._new_conn` (the Postgres-only modules connect through it) raises
  `ServerOnly`. Never reach Postgres-only code another way. (The post-deploy runner
  connects itself, after branching on the store, to hold its own lock.)
- **Local mode is a process-level switch** (`config.enter_local_mode()`, set by
  `mayinsa mcp` and every CLI command but `serve`/`migrate`/`user`): settings from
  `<data dir>/config.env` first, then the process env for what it leaves out, never the
  working folder's `.env` (an agent's folder is the user's own project), the store a
  SQLite file in the data dir unless `DATABASE_URL` says otherwise (in config.env, or the
  environment: the server container's operator CLI has no config.env). `mcp` and
  `hook session-start` given
  `--data-dir` (what `install` writes for a client) drop a store named in their
  environment: that folder alone decides, as a client passes its processes different
  environments (`cli._pinned`). A local start prepares the store with
  `local.startup.prepare` (both stages under one lock; it takes the write lock only when
  a migration is pending); nothing else may migrate a local file at startup. The
  session-start hook (`local/hook.py`) is not a start: it never creates, migrates or
  waits on the store (an older or newer level is one line), and reading a file's level
  goes through a read-only connection (`store.sqlite.read_only_uri`). A running
  session meets a file a newer client migrated on its next read or write: the SQLite
  store checks `PRAGMA user_version` as each begins (`SchemaTooNew`, a `MemError`).
  The deprecated MCP aliases are the hosted server's only (`alias()` in `build_mcp`). A server process never enters local mode, and the hosted MCP tools
  keep `project` required; only `build_mcp(Local(...))` publishes it optional, filled
  by `local.binding` (looked up per call; item references go through
  `binding.scope_refs`, `merged_into` included, so a default never narrows a version id).
- **The core install is mcp + pydantic + typer + anyio** (pyproject `dependencies`; the
  MCP SDK brings its own starlette, uvicorn and pyjwt); psycopg, fastapi,
  python-multipart, redis, bcrypt and the ML packages live in extras (`postgres`,
  `server`, `pgvector`). A module the local path loads never imports an extra's package
  at module level: type hints under `TYPE_CHECKING`, the import at the point of use
  through `extras.need`. Only the server-only modules (`SERVER_ONLY` in
  `tests/unit/test_dependencies.py`: http_api, dashboard, oauth, core/accounts,
  core/oauth_state, store/postgres, relevance/*, the embed worker) may, and that test
  fails on any other. `tests/integration/test_light_install.py` runs the local product
  with those packages unimportable and records every attempt to import one.
- **A post-deploy module declares its stores** (`DIALECTS = ("postgres", "sqlite")`,
  branching on `ctx.dialect`). The three Postgres-era modules are settled by the SQLite
  baseline (`migrate_sqlite.SETTLED_BY_BASELINE`); `tests/unit/test_migrations_packaging.py`
  fails on any other module that doesn't run on SQLite.
- **`core/service.py`** is the single logic layer; all three interfaces are thin adapters
  over it. Put business logic there, not in an interface.
- **`core/accounts.py`** is the ISOLATED identity swap-seam — the only file touching
  `fg_users`. To move auth to Supabase/an IdP later, reimplement this one file. Don't leak
  user-identity SQL anywhere else.
- **`interfaces/oauth.py`** is a full OAuth 2.1 AS+RS for hosted MCP connectors (ChatGPT,
  Claude Desktop/web). Static bearer (Claude Code) still works in parallel. State is
  persisted in `fg_oauth_state` / `fg_oauth_approvals`; keep signing keys stable across workers.
- **`interfaces/dashboard.py` + `interfaces/web/`** serve the browser workspace at `/app`.
  Cookie auth is deliberately separate from bearer auth. Keep CSRF protection,
  private response headers, and text-only rendering of stored content intact.

## Gotchas

- **Migrations are two-stage** ([docs/ops/migrations.md](docs/ops/migrations.md)). Schema
  `.sql` is additive only (no DROP/RENAME: the old build still serves during a deploy).
  Backfills and drops are post-deploy modules with `precondition`/`forward`/`verify`.
  Never edit an applied migration file (checksum guard).

- **Item numbers are assigned by the database** (0010 triggers): a version inserted with its
  `supersedes_id` continues its predecessor's item, anything else draws the project counter.
  Always insert a new version WITH `supersedes_id` (the store does); never link it afterwards.
- **Items, not rows.** Agents name an item by `#n` (with its project) or any version id;
  `core/refs.py` resolves both to the live version (following merges). Every read shape
  carries `item`; a row shown outside its own project (global preferences in a pack) is
  rendered qualified, `global#12`, and `project#n` resolves in that project, so it never
  lands on the local `#12`. Items never link or merge across projects. Every new version
  carries over unspecified attributes (metadata merges, and a null value removes a key;
  the key, external id, body, fields and status stay unless the write names new ones),
  except `agent` which is never inherited across versions (each version stamps its own
  writer from `Caller.agent`; dedup leaves the earlier version's writer intact). A pinned
  `Caller.default_niche` scopes `context`/`session`/`remember` on non-global projects (with
  deferred auto-creation on first actual insert; explicit `niche="/"` overrides to
  project-wide). Only the user puts a rule in
  force: an agent-origin rule is `proposed`, and an agent can't change or reopen a rule the
  user set or retired (via remember or update); declining a proposal moves it to `retired`
  (never deleted) and records `decline_proposal` in `fg_audit_log`; the user restating a
  proposal makes it replace the rule it was proposed against. A keyed correction keeps the wider of the old and new scope (narrowing
  a rule needs an explicit `update(niche=...)`). `forget` and `merged_into` never follow
  a merge to its target. Merges point straight at the final live item (`repoint_merges`),
  so history and forgetting reach merged items in one hop: `get(history)` shows what was merged
  in (each wording once, with its body), forgetting an item withdraws what was merged into
  it, a hard delete purges it too. Every merge (a confirmed proposal included) goes through
  `memories._merge_link` and every hard delete through `memories._purge_item`; never add a
  `merged_into` link or purge an item any other way. The one path that writes rows exactly
  as given (ids, item numbers, times, links: the store's `restore_*` methods) is an import,
  `core/transfer.py`, after `transfer.parse` has checked the whole file against those same
  rules (one live version per item, flat merges, statuses by kind); the chokepoint test
  holds it there. A target project that holds nothing is dropped and recreated with the
  file's ids (`drop_empty_project`; its own extra types and niches come back as they
  were), and its `updated_at` records the fill, which is how a listing that began before
  it knows to refuse its cursors (`items._listing_cursor`). An export carries every column the core reads: a column added to
  `fg_memories`, `fg_types`, `fg_niches`, `fg_projects` or `fg_links` goes into
  `store/sql.py`'s column lists and the export format (currently `transfer.VERSION = 2`,
  which reads v1 and refuses v3+: bump `transfer.VERSION` on schema additions, and keep
  reading every older version: a backup must stay importable).
- **Listings stay complete under writes.** Any item touched at or after the listing's
  start (`store.listing_start()`: the oldest open transaction of this service, since a
  row carries its writer's transaction start) goes to the end of the order, marked
  `changed`; never key a page on a value without that rule. Pages are read in SQL:
  `item_tally` for the counts (`scored_times` for stale scores), `item_rows` for the
  rows past the cursor in two phases
  (untouched since the start in the page's order, then the changed ones by number).
  The store's order must be exactly the order of `items._sort_key` (the cursor's key):
  a new sort or column changes both and `tests/integration/test_items_paging.py`.
- **No domain type slugs in the core.** What one domain needs (GTM's claim types, its
  drift hint, the ledger type `log_entry` ensures) lives in its preset (`presets/`). A
  project's preset is recorded at creation, but a preset's claim checks and count hints
  (`presets.with_claims`, `presets.count_hints`) follow the types a project holds,
  whichever build or path created it; never key behaviour on a type slug in `core/`.
- **No server-side prepared statements** (`prepare_threshold=None`): a cached `SELECT *`
  plan breaks when a migration adds a column. Don't turn them back on.
- **Ids from the store are strings** (`_ids_as_text` in `store/postgres.py`), as the
  protocol says; never compare a raw psycopg UUID with a string id.
- **A canonical key comes only from the caller** (explicit `subject`, or every one of the type's
  `subject_keys` in metadata). A write without one is its own entry, never a replacement:
  the old hidden per-type key made unrelated rules replace each other in production.
- **Every ranked/ordered query ends in a unique tie-breaker** (`..., m.id`), or equal scores come
  back in physical order and a table rewrite silently reorders results.

- **Every line an agent reads ends with its provenance** (`render.provenance`:
  `[origin date agent via client]` — `agent` omitted when unset, all parts of the version
  shown, the date in UTC). A new read shape must carry
  `origin`, `client`, `agent`, `saved_at` and `body_chars` from the store (`PROVENANCE` in
  `store/sql.py`, used by both stores) and render them through `render`; an agent handle
  enters through `taxonomy.slugify_agent` / `render.agent_label`, a client's name only ever
  reaches text through `render.client_label`, and an outside caller's name enters
  through `render.external_client` (only the dashboard and CLI may read as themselves).
  Rule caps measure the whole rendered line.
- **Write notes are structured** (`models.WriteNote`; `RememberResult.note` is computed
  from `notes`, and passing `note=` is refused). Advisory notes carry a code (`unkeyed`,
  `no_reason`); an interface with its own controls says them in its own words by code
  (`browser.in_dashboard_words`), never by matching text.
- **MCP tools answer in text, never JSON plus text.** The nine tools return
  `core/render.py` text with `structured_output=False`: a `-> str` tool is otherwise
  wrapped into structuredContent, and Claude Code then shows the model only that. Core
  refusals raise `ToolError` (the client sees `isError`). The deprecated aliases keep
  their old JSON and error-as-data shape exactly; don't "modernize" them, remove them in
  a later release once the logged alias calls stop.
- **A batch entry speaks only for itself** (`memories.ENTRY_FIELDS`): who wrote it
  (`created_by`, `agent`) and through which interface (`source`, `client`) come from the
  server-side caller, never from tool arguments, HTTP bodies or batch entries.
- **`/mcp` vs `/mcp/`**: the middleware rewrites bare `/mcp` → `/mcp/` in-place so hosted
  connectors don't lose the auth header on a 307. Don't "fix" it into a redirect.
- **`slugify` neutralizes `_` and `%`** (→ `-`), which is what keeps the niche `LIKE
  'parent/%'` queries injection-safe. Keep it that way.
- **Concurrency:** the write path retries on unique-violation/deadlock/serialization (→
  deduped/updated, never a raw 500). Accounts signup uses `ON CONFLICT DO NOTHING`. Preserve
  these — don't reintroduce SELECT-then-INSERT races.
- Config is `@lru_cache`d (`get_settings()`); call `load_settings()` directly or
  `get_settings.cache_clear()` in tests when you change env.

## House rules for this repo

- Match the existing terse-comment style: explain the **why** (business/security reason),
  not the what. See the docstrings in `oauth.py`/`accounts.py` for the register.
- When you touch security-relevant code, run `tests/integration/test_oauth.py` and
  `test_accounts.py`, and update [docs/security.md](docs/security.md) if the control changed.
- Keep outputs compact — this is a memory service; verbosity in a pack defeats the purpose.
