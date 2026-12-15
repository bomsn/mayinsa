# Architecture

Mayinsa is a **push-first, deterministic** memory service for AI agents. The whole
design follows from one inversion and one constraint.

## The inversion: push, not pull

Vector/semantic search is a *pull* mechanism — the agent must already suspect a memory
exists to query for it, so it fails silently ("you had to know to search"). Mayinsa
inverts that: the agent declares *where it is* (a project, optionally an activity/niche
and a weak hint) and the service **assembles and pushes** the right, compact context.
The taxonomy is the retrieval mechanism, not a filter on top of search.

## The constraint: smart by structure, no LLM in the path

All intelligence is deterministic — taxonomy + per-type surfacing policy + rule-based
dedup/supersession + Postgres text relevance. There is **no LLM in the read or write
path**, avoiding per-call inference latency and unpredictable merge behavior. Embeddings
remain an **opt-in** layer (`EMBEDDINGS`), off by default, so the base install carries no
ML dependency.

## The model: PROJECT → NICHE → TYPE

Fully dynamic (created at runtime, nothing hardcoded); every query is hard-scoped by
project, so one service serves many projects with no cross-talk. **NICHE doubles as the
activity or department axis** (`blog`, `reddit`, `support`) — entering a niche (or pinning
one as a caller's default department) hands over its whole kit.

**TYPE carries the retrieval config as data** — the whole extensibility story. Two dials:

- **Surfacing policy** — `always` (pinned, every call, bounded + reject-on-overflow),
  `digest` (recent-N rolling view), `on_query` (long tail, only on a matching hint),
  `reference` (compact "see also" pointers).
- **Merge mode** — `canonical` (one live value per subject key; a new write supersedes,
  bi-temporally, never deleted) or `log` (append-only; exact + near-dup dedup).

**Presets** (`src/mayinsa/presets/`) are the starting taxonomy a new project gets, as
data. Every way a project comes into being (`create_project`, a `remember` or the GTM ledger write
that creates it, the dashboard) applies one and records it in the project's metadata:
`default` (preference and decision rules, an idea/plan/task backlog, progress, research
and doc notes, dead ends, runbook pointers) unless `gtm` is asked for (brand rules, content
ledger, claims, and outreach types and niches for GTM workflows).
A preset also carries the reads its domain adds, so the core hardcodes none: which types
hold published claims (the deprecated `find_claims` searches those) and the drift-check hint a pack shows
while they exist. Those checks follow the types a project holds, not how it was created
(the GTM ledger write adds that type to any project), exactly as the old hardcoded check did,
so existing projects keep their behaviour with no data change. A project created before
presets has none recorded and counts as the preset whose claim types it holds, else the
default. A preset only adds missing types and niches, and only at creation: naming
another preset for an existing project is refused.

## Retrieval: `context()`

Returns a compact router pack: `pinned` + `digests` + `matches` (only with a hint) +
`references` + a `catalog` that advertises what niches/types exist (each type with its
kind, key and what belongs in it) + `meta` (budgets, caps and what was held back).

Over MCP every result is compact text (`core/render.py`): labelled lines such as
`#142 idea open @gtm/reddit i4 e2 c3 41d: summary`, never JSON, which was ~80% of a
pack's tokens and which Claude Code would show the model instead of the text when a
result carries both. HTTP keeps the structured models; both carry the same selection,
because every budget is measured on the text an agent reads.

`pinned` holds the rules in force for the scope: the project's own first, most
important first (who put the rule in force, the user's own before imported ones; then
the most specific scope, this niche before the project; then the type's priority,
salience and recency), then the global rules (the user's cross-project preferences).
The two layers are capped apart, the way layered instruction systems give the user
level its own allowance: `PINNED_MAX_RULES` (30) / `PINNED_MAX_CHARS` (6,000) for
the project's rules, `PINNED_GLOBAL_MAX_RULES` (15) / `PINNED_GLOBAL_MAX_CHARS`
(4,000) for global ones: at most 10,000 characters of rule lines together, line breaks
included (each rule
costs its whole rendered line: number, type, text, `+why` and provenance tag), the size
of a Claude Code hook's output. Where a
global rule conflicts with a project rule, the project rule wins, and the pack says so.
Neither cap shares the token budget (`CONTEXT_TOKEN_BUDGET`, or `budget=`), which
belongs to records, references and matches; `budget=0` means rules only. A rule a cap
leaves out is named in a hint with its type and the start of its text (past 1,500
characters of labels, by number only), plus the cap that held it, and still applies. Hints also name proposed rules waiting for the user and count
the open/stale backlog. Shown items get `last_surfaced_at` (best effort, at most daily,
never blocking a read or a writer). `list` answers "what's on our list?" completely and
counted (`sort="roi"` ranks; counts come from counting queries and each page reads
only its own rows, in order past the cursor), `search_memory` finds what was said about something, and
`get` reads items in full within a token budget (default 10,000): an item is never cut; those
that don't fit are named for another call, and a long history continues by cursor.

## Write path: a deterministic hygiene gate

Every `remember` passes: normalize → lint (reject conversational cruft, secrets,
over-long, bare questions — with `allow_meta`/`allow_sensitive` overrides) → dedup
(exact hash, or structured `dedup_keys` for log types; trigram near-dup otherwise) →
merge decision (ADD / UPDATE / NOOP) → bi-temporal supersede (Zep-style timestamp
bookkeeping, never a destructive edit). Concurrent identical/canonical writes retry on
unique-violation/deadlock and resolve to deduped/updated, never a raw 500.

## Components

```
src/mayinsa/
  config.py db.py identity.py migrate.py post_deploy.py models.py ratelimit.py
  names.py (public package & client names) · oslock.py (cross-process file lock)
  local/      local mode: paths (data dir, unsafe places) · binding (folder -> project)
              · startup (both migration stages under one lock) · doctor · calls (the
              tool-call log: counts per call, never memory text)
  migrations/ postgres/NNNN_*.sql (schema: 0001..0010 core + item model, 0011 agent identity,
              0012 per-agent keys, 0013 board, 0014 notes, 0015 tenant RLS, 0016 account
              security, 0017 active GIN indexes, 0018 RLS hardening) · sqlite/ (0010 v2
              baseline, 0011 agent identity, 0013 board, 0014 notes) · post_deploy/
  core/       decisions: merge pack trigram hygiene dedup budget ranking ·
              items (list, search, get) · board (claims, leases, stages, trails) ·
              notes (agent-to-agent handoff notes) ·
              proposals (weekly proposals digest) · kinds refs render ·
              orchestration: memories surfacing recall taxonomy gtm service ·
              transfer (export/import, one JSONL file, any store to any store) ·
              markdown (the live items as files for review in pull requests) ·
              server-only SQL: accounts agent_keys oauth_state browser
  presets/    starting taxonomies as data: default (incl. decision & dead-end digest types) ·
              gtm (types, niches, claim types, decision digest types)
  store/      storage seam: base (protocol) · postgres (the server store) · sqlite (one
              local file, same protocol, same rendered output) · sql (shared fragments)
  relevance/  base · pg_text (default, ML-free) · pgvector + embedder (opt-in)
  interfaces/ mcp_server · mcp_stdio (local) · http_api (mounts MCP) · cli · oauth ·
              dashboard (+ web/)
  workers/    embed_worker · compactor
  importer/   content_ledger
```

Interfaces are thin shells over `core/service.py`; all business logic lives in one place.

## Key decisions (and why)

- **No LLM anywhere** → predictable, cheap, no per-call inference cost; the taxonomy is
  the intelligence.
- **Postgres for the server, SQLite for a local file** → the same core and protocol on
  both (`DATABASE_URL` picks: a Postgres URL or `sqlite:///<path>`); every service test
  runs on both and the same writes render the same. Accounts, OAuth, the dashboard and
  pgvector are server features, Postgres only; pgvector is additive, never required.
- **Local mode is a client, not a server** → `mayinsa mcp` (stdio) and the CLI start
  per session or command on this machine's file, prepare it themselves (both migration
  stages under one lock), read their settings from the data directory's `config.env`
  before the environment (never the folder they work in), and take the project from the folder's binding when a call
  leaves it out. The hosted server is unchanged: no binding, `project` required.
- **`fg_` table prefix, no cross-table FKs** → shares a Postgres instance safely; isolates
  completely by pointing `DATABASE_URL` at a dedicated database.
- **One file for public names** (`names.py`) → the command, MCP server name, data folder,
  binding file, export format, page titles, cookies and Redis keys all come from it;
  settings carry no prefix, except the two a user's shell holds (`MAYINSA_DATA_DIR`,
  `MAYINSA_PROJECT`).
- **Bi-temporal, append-only history** → "live forever," current-state and point-in-time
  both queryable; hard deletes are audited.

## Design influences (deterministic implementations)

Letta memory blocks (bounded pinned slots) · Zep/Graphiti bi-temporal supersession ·
mem0's ADD/UPDATE/NOOP vocabulary (deterministic judge) · supermemory `external_id`
upsert + inject-time dedup · Cognee content-hash dedup · Cursor/Claude Code surfacing
policies + hard token budgets · Aider structure-only relevance · Vale linting-on-write ·
Zettelkasten/PARA atomic notes + tiers.
