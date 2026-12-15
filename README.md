# Mayinsa

A standalone, cloud-hostable **memory service for AI agents**. It gives any agent a
durable, self-curating "second brain" per project — reached primarily over **MCP**,
with an **HTTP API** and **CLI** as siblings over one shared core.

Its defining idea is **push, not pull**: the agent declares *where it is* (a project,
and optionally an activity/niche and a weak hint) and the service **assembles and
pushes** exactly what matters — compact, never a blob dump, and never a "you had to
know to search for it" miss. All intelligence is **structural and deterministic —
there is no LLM anywhere in the read or write path.**

---

## Why deterministic memory?

Search-first memory engines typically put an LLM in the write path for fact extraction and
ADD/UPDATE/DELETE merge judgments. Mayinsa is built for the opposite requirement:
**deterministic, zero-LLM intelligence by default**:

- **Zero AI cost or latency in reads and writes:** Taxonomy, per-type surfacing policy,
  rule-based dedup/supersession, and Postgres text relevance handle organization and
  retrieval without any language model in the critical path.
- **Explicit, typed knowledge:** Entries are structured rules, backlog items, records,
  notes, and pointers with clear provenance and rationale — not unstructured chat logs to
  be re-mined on every write.

Embeddings remain available as an **opt-in** layer that calls an embedder directly
(off by default), so the base install carries no ML dependency.

---

## The model

`PROJECT → NICHE → TYPE`, fully dynamic (created at runtime; nothing hardcoded).
Every query is hard-scoped by project, so one service serves many projects with no
cross-talk. **NICHE doubles as the activity axis** (`blog`, `reddit`, `linkedin`) —
entering a niche hands over its whole kit.

**TYPE carries the retrieval configuration as data** — this is the whole
extensibility story. Two orthogonal dials per type:

**Surfacing policy** — how memories of this type reach the agent:

| policy | behavior |
|---|---|
| `always` | pinned; returned on every in-scope call, no query (the "never-miss" guarantee). Bounded by a per-item `char_limit`, reject-on-overflow. |
| `digest` | a compact recent-N rolling view of a log. |
| `on_query` | long tail; surfaced only when a `hint` matches (pg_trgm + full-text). |
| `reference` | pointers only (e.g. to a skill/runbook); a compact "see also" stub. |

**Merge mode** — how a write reconciles with what exists:

| merge_mode | behavior |
|---|---|
| `canonical` | one current value per `subject` key; a new write with the same key **supersedes** the old (bi-temporal, never deleted). |
| `log` | append-only; exact + near-duplicate dedup only. |

**Every line says where it came from.** An agent reads each entry with its provenance:
`#202 hard-decisions @gtm/reddit: Reddit comments never include a link in the first reply
on a thread. +why [user 2026-10-10 via claude-code]` (or `[user 2026-12-07 support-bot via
claude-code]` when written by a named agent handle). That is who declared it (`user`,
`agent`, `import`, `system`), when this version was saved, optionally which named agent
wrote it, and through which client.
`+why` marks a rule whose reason is stored in its body, one `get(#n)` away. Agents treat
agent-origin entries as leads to check. A rule saved without a reason gets advice to
add the user's reason, never a block. Failed approaches go in the `dead-end` type, with
the conditions they failed under.

### The daily-driver loop

```
context(project)                         -> north-star + progress digest + a catalog
                                            of what niches/types exist (so the agent
                                            discovers what it can pull)
context(project, niche="blog")           -> the full blog kit: voice rules (pinned),
                                            recent posts (digest), a drift-check hint
                                            for idea-dedup, skill pointers (reference)
context(project, niche="blog", hint=...) -> the above + best on-query matches
```

The returned pack is compact by construction and cheap enough to call at the start of
every task: over MCP it is plain labelled lines, not JSON. A project's rules and the
global rules each have their own cap, so neither crowds out the other or the recent
records and matches, and any rule a cap holds back is named (with a short label while
they fit 1,500 characters, past that by number), never silently dropped; a catalog advertises what else exists; `search_memory` checks a claim
or idea against everything said before.

---

## Write hygiene — clean enough to live forever

Memory stays contained via a **deterministic validation gate on every write** (no AI):
it rejects conversational cruft ("as we discussed", "let me now…"), first-person
process narration, meta/session chatter, raw secrets/credentials (unless
`allow_sensitive`), over-long blobs, and bare questions — and dedups exact and
near-duplicate content. A rejection returns a machine-readable reason the agent can
fix and retry. Superseded facts are invalidated (bi-temporal), never deleted, so the
active surface stays small while history lives forever.

---

## MCP tools

Nine tools, each answering in compact text:

| Tool | For |
|---|---|
| `context(project, niche?, hint?)` | The pack to load first: rules in force, notes, active board items and unread handoff notes (when any), recent records, matches, what exists (`niche="/"` overrides a pinned default department). |
| `remember(project, type, content, ...)` or `remember(project, entries=[...])` | Save one entry or up to 25; returns `#n` and similar items (`niche="/"` writes project-wide). |
| `update(item, project, ...)` | Change an item by `#n` (or any version id): status, scores, body, niche (`"/"`: project-wide), key, `merged_into`. |
| `list(project?, kind?, status?, agent?, since?, stage?, claimed_by?, sort?, group_by?, ...)` | Everything that matches, complete and counted; filter by `agent`/`since`/`stage`/`claimed_by`, group by `agent`, `sort="roi"` ranks; no project lists the projects. |
| `search_memory(project, query, ...)` | What was said about something, old versions included on request. |
| `get(items, project?, history?, budget?)` | Items in full, with links, board state/trail, and unread item handoff notes when present; `history` adds every version and what was merged into the item. Fits a token budget: items that don't fit are named, never cut. |
| `forget(item, project, reason?, hard?)` | Withdraw an item (audited). |
| `board(project, action?, item?, stage?, blocked_on?, note?, ttl_minutes?, ...)` | Shared coordination whiteboard: atomic leases (`claim`, auto-renewed by calls, stale takeover), stages (`open`, `in_progress`, `blocked`, `done`, `dropped`), capped trail (`note`), `release`, `show`. |
| `handoff(project, action?, body?, item?, niche?, to_agent?, id?, ttl_hours?, ...)` | Short bounded agent-to-agent handoff notes (`list`, `send`, `ack`) with server-side sender identity, TTL, rate limits, and untrusted-data framing. |

The tools these replaced (`recall`, `find_claims`, `log_entry`, `list_projects`,
`list_niches`, `list_types`, `create_project`, `create_niche`, `create_type`) still work
with their old arguments and JSON answers, as deprecated aliases; `update` and `forget`
still accept `memory_id` and `force` (answering in text, like the other tools). Each use
of an old name is logged and its answer names the replacement; a later release removes
them.
The HTTP API mirrors them under `/v1` (`POST /v1/context`, `/v1/remember`, `/v1/update`,
`/v1/forget`, `/v1/list`, `/v1/search`, `/v1/get`, plus `GET /v1/board`,
`POST /v1/board/{claim,stage,release,note}`, `GET /v1/handoff`, and
`POST /v1/handoff/{send,ack}`) in structured JSON, with item
references in the request body; the routes these replaced still answer, with a
`Deprecation` header and a link to their successor. The CLI has the same commands
(`mayinsa list my-project --sort roi`, `mayinsa proposals`, `mayinsa board show my-project`,
`mayinsa handoff list my-project`,
`mayinsa update '#12' --project my-project --status done`), printing the same text by
default and JSON with `--json`; whatever you type there is saved as yours. On the hosted
server, the dashboard also includes a **Proposals** view (grouped by department then
agent, with one-click put in force or audited decline to `retired`, plus read-only recent
decisions and dead ends; nothing blocks on review), a **Board** view (active and stale
agent claims, blockers, capped trails, unread agent-to-agent handoff notes with one-click
acknowledge, and owner release or mark done), and an
**Agents** view (mint hashed per-agent API keys with a pinned handle, optional default
project and department, one-time reveal with copy-paste snippets for Claude Code, Codex,
and HTTP/SDK, throttled `last_seen`, and immediate revocation). See [docs/architecture.md](docs/architecture.md) and
`src/mayinsa/interfaces/mcp_server.py` for signatures. Full operating docs are in **[docs/](docs/README.md)** (deploying,
Cloudflare/TLS, database, connecting, security).

The MCP server uses the official `mcp` SDK (v2, `MCPServer`) in **stateless streamable-HTTP**
mode, mounted into the FastAPI app at `/mcp` on a single port (one nginx upstream).

---

## Run it locally

On one SQLite file in your data directory, with no server: an agent client starts
`mayinsa mcp` over stdio (see [connecting](docs/ops/connecting.md#local-mode-stdio-one-machine)).
It needs Python 3.11 or newer and a tool installer, [pipx](https://pipx.pypa.io) or
[uv](https://docs.astral.sh/uv), so the `mayinsa` command is on the PATH your agent
clients start it from (a plain `pip install .` works inside a virtual environment, but a
client then needs that environment's full path to the command, and many systems refuse
`pip` outside one). Each agent client you connect must have started once on this
machine (it creates its settings folder then):

```bash
pipx install mayinsa             # or: uv tool install mayinsa  (the core: stdio MCP, the CLI, a SQLite file)
pipx ensurepath                  # once, then a new terminal: puts pipx's folder on PATH
mayinsa install claude-code      # and/or: mayinsa install codex (shows the plan, asks first)
# Optional: pin a named agent handle and default department (niche):
# mayinsa install claude-code --name support --agent support-bot --niche support
cd ~/code/my-project && mayinsa bind my-project             # agents here may leave project out
mayinsa remember . decision "Use SQLite for the local store." --metadata '{"topic":"storage"}'
mayinsa context                                             # the bound project's pack
mayinsa doctor                                              # where the store is, and is it safe there
```

(In Windows PowerShell 5.1, write the JSON's inner quotes as `\"`:
`--metadata '{\"topic\":\"storage\"}'`; it drops plain ones before the program sees them.)

`mayinsa install claude-code|codex` connects a client: the memory server in its MCP
configuration and a SessionStart hook that pushes the rules in force at every session
start, after `/clear` and after compaction (so the agent never has to remember to ask;
the hook prints plain text that fits both clients' limits and never fails a session
start). Both carry the data folder this terminal uses (and `MAYINSA_PROJECT`, if it pins
one), so the terminal, the server and the hook share one store whatever environment the
client gives them. It shows the plan and asks first (`--yes` skips that, `--dry-run`
writes nothing), never touches another tool's entries, keeps a copy of each file it
changes, and says how to trust the hook; `--check` says whether a client still matches
this terminal (doctor says it too), and `--remove` takes its entries out. Or paste one
line into your agent and let it do this for you: "Install Mayinsa memory: read
INSTALL.md in <this repository> and follow it" ([INSTALL.md](INSTALL.md)).
[connecting](docs/ops/connecting.md#local-mode-stdio-one-machine) shows exactly what it
writes.

The first start creates and migrates the file; every client start runs both migration
stages under one lock, so sessions starting together never race. A local server logs
each tool call to `calls.jsonl` in the data directory: the tool, latency, size and what a
budget or cap left out, never what memory says (`CALL_LOG=off` stops it; see
[security](docs/security.md)).

To run the server instead (HTTP API, hosted MCP, the browser workspace, on Postgres):

```bash
docker compose up --build        # Postgres (pgvector-capable) + API/MCP on :8080
# migrations run automatically on container start; fg_* tables are created.
curl localhost:8080/health
```

Or from a venv against your own Postgres:

```bash
pip install -e ".[dev]"
export DATABASE_URL=postgresql://mayinsa:mayinsa@localhost:5432/mayinsa
mayinsa-migrate                       # create fg_* tables
mayinsa create-project my-project
mayinsa create-type my-project brand-voice --policy always --merge canonical --subject-keys aspect
mayinsa remember my-project brand-voice "Voice is 'we', evidence-first." \
      --metadata '{"aspect":"tone"}'
mayinsa context my-project
mayinsa serve                         # API + MCP on :8080
```

(The everyday commands are a local client: a `DATABASE_URL` in the data folder's
`config.env` wins over the exported one, so leave it out there for this.)

Review memory beside the code: `mayinsa export --markdown memory` writes the bound
project's live items as Markdown files into `memory/` (one file per item,
`<project>/<kind>/<type>/<n>.md`, with an index per project), the same bytes for the
same memory, so a pull request's diff shows exactly what changed in memory; a forgotten
item's file is removed. `--check` writes nothing and exits 1 when the folder is stale,
2 when the check itself can't run (no store, an unknown project). It is one way: change
memory with `update`, not by editing the files. The tree holds the projects named
(`--project`), else those it already holds, else the folder's bound one; the `global`
project's rules, which every pack shows, are in it only when named
(`--project my-project --project global`). A tree that holds a project the export
doesn't name is refused, naming it, since its files would be removed (a project the
store no longer has is removed from the tree). It
writes only the paths of its own layout (`index.md`, `.gitattributes`, `<project>/...`),
leaves any other file in the folder alone, refuses a folder whose `index.md` isn't its
own (a tree written before the rename, marked `foreground-markdown`, still counts as its
own) or that is a repository's root (holding `.git`), and refuses to replace a tree
exported from another store's project of the same name. Keep it fresh by running the
export before committing (`mayinsa export --markdown memory && git add memory`);
a CI job can `--check` only where it reaches the store (or a copy: `export` to JSONL,
`import` into a scratch SQLite file, then `--check` against that).

Back up, move or restore memory with one file, between any two stores (a local file and
a Postgres server, either way):

```bash
mayinsa export -o memory.jsonl                                  # every project (--project p: some)
MAYINSA_DATA_DIR=~/other-memory mayinsa import memory.jsonl --dry-run   # what it would do
MAYINSA_DATA_DIR=~/other-memory mayinsa import memory.jsonl             # all or nothing
docker compose exec -T app mayinsa export > memory.jsonl        # a server's store, from its container
docker compose exec -T app mayinsa import - < memory.jsonl      # ... and into it (stdin)
```

(`MAYINSA_DATA_DIR` names another data folder, whose `memory.db`, or the store its
`config.env` names, is the target. Exports write format version 2, carrying each version's
`agent` handle; `import` also reads version 1 files and pre-rename `foreground-export`
files.)

The file holds every version of every item (live, superseded, merged, forgotten) with
its id, item number, times and provenance, and the links, niches and types, so the
target reads the same as the source (byte for byte on a store of the same kind; across
kinds only search's term matching differs, as it always does) and `#n` and version ids
keep working. In a container, write through stdout as above: a file written with `-o`
inside it is lost at the next deploy (and `>` empties the target even when an export is
refused, so keep the previous backup until the new one is checked). A hard-deleted item is in no file, and a forgotten one comes back forgotten. A
project that already holds memories (or ever handed out an item number) is refused
unless `--replace`, which purges what it holds first (each item audited as a hard
delete); one never written to (the `global` project a new store starts with) takes the
file's definitions. On Windows write the file with `-o`: PowerShell's `>` re-encodes
what it redirects. Not in the file: the server's accounts, sessions, OAuth state, hosted per-agent keys
(`fg_agent_keys`), operational coordination state (`fg_board`, `fg_board_trail`, `fg_notes`), the audit log, and embeddings. An import
is one transaction that holds the projects it fills: agents' writes to them wait until
it commits (on a local file, every write waits), a few seconds for thousands of items
and a minute or more for tens of thousands, past which their calls may time out, so
import into a store while no agent writes to it. `--replace` drops whatever was written
to those projects after the file was exported, and is refused where hard delete is off
(`ALLOW_HARD_DELETE=false`). A file whose store hadn't run a data step this release
ships is refused, saying how to bring it up to date (through a scratch local store when
that store is gone).

What an install brings: the core (`pip install mayinsa`) is the MCP SDK, pydantic, typer and
anyio, and runs the whole local product. Extras add the rest: `[postgres]` (psycopg, for a
team's Postgres), `[server]` (the HTTP API, dashboard, accounts and OAuth: fastapi,
uvicorn, redis, pyjwt, bcrypt, plus `[postgres]`; the Docker image installs this),
`[pgvector]` (opt-in embeddings), `[dev]` (the server plus the test tools; from a source
checkout, `pip install -e ".[dev]"`). A command
that needs an extra the install lacks says which one. No dependency, extra or module
calls a language model; `tests/unit/test_dependencies.py` fails if one ever does.
Licensed under the Functional Source License 1.1, Apache-2.0 future license
(`FSL-1.1-ALv2`, in `LICENSE`): source-available, not open source. You may use, read,
modify and self-host it for any purpose but a competing use (offering it to others as a
commercial product or service that substitutes for it); each version also becomes
available under Apache-2.0 two years after its release. Created by bomsn
(github.com/bomsn); copyright 2026 Falako Ltd, the licensor.

The memory service (MCP, HTTP `/v1`, the CLI) behaves the same on both stores: the same
writes give byte-identical packs, lists and `get`, and search scores that agree to
four decimals. The
server features keep their state in Postgres: on a SQLite file there is no dashboard,
no OAuth (only the static `API_TOKEN`), no accounts, no hosted per-agent keys, and no
embeddings, and asking for one says so (`ServerOnly`, HTTP 501). Term matching differs in two documented ways
(stemmer; words joined by punctuation): see the CHANGELOG. On both stores search
matches whole words, so in text written without spaces (Chinese, Japanese) a fragment
of a run (`日本語` in `日本語のメモ`) is found only when the text is similar enough as a
whole; query with the run as it is written.

A new project starts with the `default` preset's types (rules, a backlog of
ideas/plans/tasks, progress, notes, pointers); `create-project my-project --preset gtm`
starts it with the GTM types and niches instead. Import an existing local ledger:

```bash
mayinsa import-ledger my-project path/to/content-ledger.md
```

---

## Configuration & the relocatability contract

### Browser workspace

Open the service's root URL to sign in or create a Mayinsa account.
The dashboard at `/app` provides a project sidebar, a 3-step onboarding checklist for new
workspaces, paginated memory browsing, search across content and metadata, type/category
filters, a reading pane with agent provenance, and version history. A **Proposals** view
(with a sidebar count and a non-blocking home banner on All memories when proposals are
waiting) groups open proposed rules by department then agent for one-click put in force or
audited decline (`retired`, never deleted), beside read-only recent decisions and dead
ends. Create projects, types, categories, and memories directly in the browser. Editing
preserves the previous version; archiving removes an entry from the active library without
deleting it. The **Board** view surfaces active and stale agent leases, blockers, capped
progress trails, and unread agent-to-agent handoff notes with one-click owner release,
mark done, and acknowledge actions. The **Agents** view mints hosted per-agent keys
(shown once with copy-paste Claude Code, Codex, and HTTP/SDK configs, optional default
project/department, last-seen timestamps, and immediate revocation). The **Connections**
view lists approved OAuth agents and can revoke their future renewals.

The dashboard uses an HttpOnly session cookie (30 days by default), same-origin CSRF
protection, strict Content Security Policy headers, and private `no-store` responses.
Browser cookies do not authorize `/v1` or `/mcp`; machine clients use OAuth access tokens,
hosted per-agent keys, or static bearer credentials. On Postgres (`0015`–`0018`), every
tenant table is isolated by `FORCE ROW LEVEL SECURITY` scoped per user via
`SET LOCAL ROLE mayinsa_rls`.

OAuth registrations, pending authorizations, codes, refresh tokens, and approvals live
in Postgres (`0008_oauth_state`), so multi-worker deployments and restarts preserve
connector state. Refresh tokens rotate atomically and expire after 30 days of
inactivity; an active connector renews that window. Keep `JWT_SECRET` stable across
deployments.

Deploy using `./deploy.sh`, which runs migrations automatically before starting the app
and settles post-deploy steps after `/health` passes. When using a least-privilege DB
role (`scripts/fg_role.sql`), migrations grant table DML conditionally so upgraded
deployments remain compatible.

### Environment

Settings carry no product prefix (`DATABASE_URL`, `DOMAIN`, `API_TOKEN`, ...; see
`.env.example` and `src/mayinsa/config.py`), and no other product's settings file is
ever read. A server process (`serve`, `migrate`, `user`) reads **process env > its own
`.env` (non-empty)**: the working folder's, or the file `ENV_FILE` names. An empty value
in the file counts as not set.

A local client (`mayinsa mcp`, the session-start hook and the everyday CLI commands)
reads **`config.env` in its data directory first, then the process env** for what that
file leaves out, and never the `.env` of the folder it runs in (that one belongs to your
project). The file wins because in a user's shell these unprefixed names often belong to
other programs: a dev shell's exported `DATABASE_URL` is an application's, and one line
in `config.env`, `DATABASE_URL=sqlite:///<data folder>/memory.db`, keeps every local
process on the memory store (`install` and a refused start print that exact line). Its
store is the data directory's `memory.db` unless `DATABASE_URL` names another;
`mayinsa doctor` shows which, and why. The operator's CLI inside the server's container
has no `config.env`, so it uses the container's `DATABASE_URL`. Only the two settings a
shell carries beside other programs' variables have the product's name:
`MAYINSA_DATA_DIR` (the data folder) and `MAYINSA_PROJECT` (one project for every
folder).

Key variables: `DATABASE_URL`, `API_TOKEN` (static bearer for MCP/HTTP; auth
disabled when empty — dev only), `RELEVANCE_BACKEND` (`pg_text` default |
`pgvector`), `EMBEDDINGS` (`off` default), `REDIS_URL` (optional rate limiting),
`DOMAIN`, `CONTEXT_TOKEN_BUDGET` (records and matches beside the rules, default
1500), `PINNED_MAX_RULES` (30) / `PINNED_MAX_CHARS` (6000) for a project's rules and
`PINNED_GLOBAL_MAX_RULES` (15) / `PINNED_GLOBAL_MAX_CHARS` (4000) for global rules.
Legacy server upgrades with `FG_*` env keys are handled in place by `deploy.sh`
([deploying](docs/ops/deploying.md#legacy-upgrades)).

### Database conventions

- Every table is prefixed **`fg_`**. The service **never reads or writes any
  non-`fg_` table** and has **no foreign keys** to external tables. Migrations
  create and own only `fg_*`.
- Default is the bundled Postgres from `docker-compose.yml`; `DATABASE_URL` points it at
  any other Postgres instance (shared or dedicated). **To isolate cleanly:** point
  `DATABASE_URL` at a fresh database and migrations recreate `fg_*` there.
- Extensions used (additive, DB-wide, required): `pgcrypto`, `pg_trgm`, `citext`;
  `vector` only when embeddings are enabled (separate opt-in migration `0002`).

---

## Isolate / relocate to a new host

Clone the repository, write a new `.env` (set `DATABASE_URL` and `DOMAIN`; no other
settings file is read), point DNS at the server, and run `./deploy.sh`. Mayinsa has zero
dependencies on any external application, and `./deploy.sh` automatically configures the
nginx edge, firewall, TLS certificates, backups, and health checks.

---

## Production hardening

- **Multi-tenant Postgres isolation (RLS).** Tenant tables enforce
  `FORCE ROW LEVEL SECURITY` under the restricted `mayinsa_rls` role (`0015`–`0018`),
  and transactions fail closed if `mayinsa_rls` is unavailable or ungranted.
- **Auth is fail-closed.** With `API_TOKEN` empty on a non-local `DOMAIN`, the
  app **refuses to boot** (override only with `ALLOW_INSECURE=1`). Bearer checks are
  constant-time, `session_version` invalidates sessions and JWTs immediately on
  password reset or account deactivation, and `401` responses include `WWW-Authenticate: Bearer`.
- **Self-serve account security.** Supports email verification, single-use hashed password
  reset tokens, failed-login lockout, IP/auth Redis rate limits, one-click JSONL export,
  and GDPR account deletion.
- **TLS is mandatory in prod.** `deploy.sh` configures HTTPS behind Cloudflare or Let's
  Encrypt with HSTS preload, `Permissions-Policy`, strict CSP, and per-IP edge rate limits.
- **Isolate the DB principal on shared DBs.** The `fg_` prefix is a convention, not a grant
  boundary. Run `scripts/fg_role.sql` (as an admin, after migrations) to create a role
  scoped strictly to `fg_*` objects and point `DATABASE_URL` at it.
- **Shared-Postgres guardrails.** Every connection sets `statement_timeout`,
  `idle_in_transaction_session_timeout`, and `lock_timeout` (`*_TIMEOUT_MS`); the
  request worker pool is capped (`MAX_WORKERS`) and `ALTER ROLE ... CONNECTION LIMIT`
  adds a DB-side ceiling.
- **Observability & verified backups.** Structured JSON logs with `X-Request-ID`
  (`LOG_FORMAT=json`), automated daily verified Postgres dumps (`deploy.sh --backup-db` +
  optional offsite gzip push), scratch restore verification (`deploy.sh --restore-test`),
  and unhealthy-container autoheal (`deploy.sh --heal-unhealthy`).
- **Hard delete is audited + gated.** `forget(item, project, hard=true)` writes an append-only
  `fg_audit_log` row before deleting; set `ALLOW_HARD_DELETE=false` to downgrade
  network hard-deletes to soft-forget.
- **Concurrency-safe writes & write containment.** Concurrent writes retry on
  unique-violation/deadlock and resolve cleanly, metadata is size-capped (`METADATA_MAX_BYTES`),
  the hygiene lint rejects cruft/secrets by default, the typo guard requires known
  projects/types/niches unless `create_missing=true`, and the `compactor` service ages
  superseded/forgotten rows into the cold `archive` tier daily.

## Enabling the opt-in semantic layer

```bash
# build with the extra, apply the pgvector migration, switch the backend on
docker compose build --build-arg WITH_EMBEDDINGS=1 app
export EMBEDDINGS=on RELEVANCE_BACKEND=pgvector
mayinsa-migrate --all
# run the embed worker to fill vectors (decoupled from writes)
python -m mayinsa.workers.embed_worker
```

Semantic results are hybrid-merged (reciprocal rank fusion) with the deterministic
pg_text floor — they add recall, they never replace it. If the embedder is
unavailable, retrieval degrades cleanly to pg_text.

---

## Design influences

- **Letta memory blocks** → `always` types as bounded pinned slots (`char_limit`,
  reject-on-overflow); the async compactor mirrors Letta's sleeptime compaction.
- **Zep / Graphiti** → bi-temporal 4-timestamp validity (`valid_from`/`valid_to`,
  `recorded_at`/`expired_at`); supersession is timestamp bookkeeping, never a delete.
- **mem0** → the ADD/UPDATE/NOOP vocabulary and fixed top-k retrieval — but the merge
  judge is our deterministic threshold + subject key, not an LLM.
- **supermemory** → `external_id` (customId) idempotent upsert; inject-time dedup.
- **Cognee** → content-hash dedup gate.
- **Cursor / Claude Code / Windsurf** → the surfacing-policy taxonomy; small
  always-loaded index + on-demand bodies; hard token budgets.
- **Aider** → structure-only relevance ranked to a hard token budget.
- **Vale** → banned-phrase linting-on-write as the anti-cruft gate.
- **Zettelkasten / PARA / Basic Memory** → atomic one-idea notes; active/reference/
  archive tiers; human-inspectable/editable via CLI + API.
- **ChatGPT / Claude memory** → per-project isolation; default-off sensitive capture
  with explicit override.

---

## Testing

```bash
pytest              # unit tests; integration tests on SQLite, and on Postgres when one runs
TEST_DATABASE_URL=postgresql://mayinsa:mayinsa@127.0.0.1:5433/mayinsa_test pytest  # full run
```

`tests/scenarios/` replays real agent workflows (a month of ideas, list everything,
rank by ROI, edits by id, long-form plans, rule caps, concurrent clients) as exact,
seeded checks and prints a capability scoreboard; `baseline.json` tracks known gaps.

Unit tests (config precedence, hygiene, dedup, budget) require **no database and no
ML deps** — proof that the core is embedding-free. Integration and scenario tests run
the full flow once per store: on a fresh SQLite file, and on a real Postgres (skipped
when none is reachable). The Postgres test database name must end in `_test` (anything
else is refused, because the suite writes and deletes rows); it is created on first use.

## Evaluations

`evals/` holds the published, reproducible evaluation suite:

- **Retrieval Tier (`python -m evals.run`, zero LLM spend):** deterministic ~1-month (`1m`)
  and ~6-month (`6m`) multi-agent workloads across SQLite and Postgres measuring 12
  capabilities including rule recall with overflow naming, authority guards, superseded/retired
  exclusion, 3–4 hop resolution, complete listing vs naive top-10 truncation, exact ROI ranking,
  dedup/near-dup recall, department/recipient isolation, hook byte budgets, latency, and
  honest documented limits (keyless zero-overlap contradictions; SQLite Porter vs Postgres
  Snowball stemming). See [evals/README.md](evals/README.md) and
  [evals/results/RETRIEVAL.md](evals/results/RETRIEVAL.md).
- **Agent & Longitudinal Tier (pre-registered):** paired multi-session benchmark specification
  committed before any paid model run in [evals/PREREGISTRATION.md](evals/PREREGISTRATION.md).

---

## Release notes

See [CHANGELOG.md](CHANGELOG.md) for what changed for connected agents and skills.

## Layout

```
src/mayinsa/
  config.py db.py identity.py migrate.py post_deploy.py models.py ratelimit.py
  migrations/ postgres/: 0001 base · 0002 opt-in pgvector · 0003/0005/0006 seeds · 0004 audit
              · 0007 users · 0008 OAuth state · 0009 post-deploy ledger · 0010 item model
              · 0011 agent identity · 0012 hosted per-agent keys · 0013 board · 0014 notes
              · 0015 tenant RLS · 0016 account security · 0017 hot indexes · 0018 RLS hardening;
              sqlite/: 0010 v2 baseline · 0011 agent identity · 0013 board · 0014 notes (level 14);
              post_deploy/: ledgered data migrations (docs/ops/migrations.md)
  core/       decisions: merge pack trigram hygiene dedup budget ranking ·
              items (list, search, get) · board (claims, leases, stages, trails) ·
              notes (agent-to-agent handoff notes) ·
              proposals (weekly proposals digest) · kinds refs render ·
              orchestration: memories surfacing recall taxonomy gtm service · server-only SQL:
              accounts oauth_state browser agent_keys
  presets/    starting taxonomies as data: default · gtm (types, niches, claim and digest types)
  store/      storage seam: base (protocol) · postgres (server) · sqlite (one local file)
              · sql (shared fragments)
  relevance/  base · pg_text (default) · pgvector + embedder (opt-in)
  interfaces/ mcp_server · http_api (mounts MCP) · cli · oauth · dashboard
  workers/    embed_worker · compactor
  importer/   content_ledger
```
