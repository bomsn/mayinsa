# Security model

Mayinsa is a remote service holding durable project knowledge, reachable by agents over
MCP, HTTP, and CLI. The security model isolates tenant workspaces at the database layer,
enforces constant-time credential verification, and validates writes deterministically.

## Threat model

- **Untrusted callers.** Anyone who can reach the endpoint. Mitigation: a static bearer
  token, TLS, edge + app rate limiting, fail-closed startup.
- **A compromise of this service** (co-hosted, sharing a DB). Mitigation: a
  least-privilege DB role scoped to `fg_*`, so blast radius stops at Mayinsa's data.
- **Memory poisoning / bloat.** Mitigation: the deterministic write-hygiene gate
  (secrets/cruft rejection, size caps, dedup).
- **Irreversible data loss.** Mitigation: soft-delete by default, audited hard-delete,
  pre-migration backups.

## Controls

**Authentication & transport**
- Bearer authentication required on `/mcp` and `/v1/*`: accepts the static shared secret
  (`API_TOKEN`, constant-time comparison), a hosted per-agent API key (`mayinsa_ak_*`,
  Postgres-only, SHA-256 hashed in `fg_agent_keys`, constant-time digest check), or an
  issued OAuth 2.1 access JWT (when `OAUTH_ENABLED=true`). `WWW-Authenticate: Bearer`
  (with `resource_metadata` when OAuth is active) on `401`. Even in local Postgres dev
  with `API_TOKEN` empty, an explicit `Authorization` header is verified so agent keys
  work and revoked keys return `401`.
- **Hosted per-agent keys (tenant-scoped, server-only):** created in the dashboard's
  **Agents** view (`POST /app/api/agent-keys`, behind session cookie, CSRF, same-origin,
  and `Cache-Control: no-store`). Keys carry 256 bits of CSPRNG entropy (`mayinsa_ak_`
  prefix + 43 urlsafe characters) and are stored only as SHA-256 hashes plus a masked
  display prefix (`mayinsa_ak_xxxx...yyyy`, leaving 208 bits secret). The raw key is
  returned once at creation (and wiped from browser memory on dismiss, navigation,
  revocation, logout, or `401` session expiry) and is never retrievable again. Each key
  binds a server-side `agent` handle and optional `default_project` / `default_niche`
  (capped at 256 chars / 8 segments; active keys capped per tenant and up to 500 under a
  transaction advisory lock; creation and revocation audited in `fg_audit_log` without
  ever logging the secret). Revocation (`DELETE /app/api/agent-keys/{id}`) takes effect
  immediately on the next request (zero cache window, unlike OAuth JWTs). Per-agent keys
  stay active when `OAUTH_ENABLED=false` on Postgres, and are disabled on SQLite stores.
  Keys are scoped strictly to their creator's `owner_user_id` via Postgres RLS.
- **Fail-closed boot guard:** the app refuses to start on a non-local `DOMAIN` with an
  empty token (override only with `ALLOW_INSECURE=1`). `deploy.sh` auto-generates a
  token so this never trips accidentally.
- TLS is mandatory in production (Cloudflare Origin Cert + Full-strict; the token never
  travels in cleartext). App binds `127.0.0.1` only; nginx is the sole public edge.
- **Local mode has no network surface.** `mayinsa mcp` speaks only over the stdin and
  stdout of the process its client started; whoever can start it can already read the
  file. Its caller is recorded as `local`, through the client's `clientInfo` name (the
  client's word, as a User-Agent is; `dashboard`/`cli` are refused to it as to any
  outside caller). A local client reads its settings from its data directory's
  `config.env` first and the process environment after it, never from the `.env` of
  the folder it works in, which belongs to the user's own project and may name their
  application's database. The file wins because settings carry no prefix, and in a
  user's shell a `DATABASE_URL` is usually some application's. It names the store it
  uses (never a password), and refuses a Postgres database holding no Mayinsa tables
  rather than writing to or migrating it. A project
  binding (`.mayinsa.toml`) only picks which of the user's projects a call lands in;
  the search for one stops at the repository's root, so a file planted in a parent
  folder can't reach into a repository. Its project name is slugified before it reaches
  the server instructions.

**Database & multi-tenant isolation** ([ops/database.md](ops/database.md))
- **Tenant RLS on Postgres (`0015`–`0018`):** Tenant roots (`fg_projects`, `fg_agent_keys`)
  carry `owner_user_id`. All 9 tenant tables enforce `FORCE ROW LEVEL SECURITY` scoped by
  `app.user_id` under the restricted `mayinsa_rls` role (`SET LOCAL ROLE mayinsa_rls`), and
  transactions fail closed (`RuntimeError`) if `mayinsa_rls` is unavailable or ungranted.
- Owns only `fg_*`; no cross-table FKs. On a shared DB, `scripts/fg_role.sql` creates a
  role granted on `fg_*` objects only. Per-connection `statement_timeout`,
  `idle_in_transaction_session_timeout`, and `lock_timeout` protect a shared Postgres
  from a runaway query; the request worker pool is capped (`MAX_WORKERS`).

**Rate limiting**
- Per-token (`RATE_LIMIT_PER_MIN`) and a per-IP floor (`IP_RATE_LIMIT_PER_MIN`) via
  Redis (keys under `mayinsa:rl:`); nginx enforces a coarse per-IP edge limit as the primary control.
  Per-agent keys rate-limit under `agent-key:<id>` and other bearer tokens under a
  16-hex SHA-256 prefix, so no raw credential fragment is written to Redis keys.

**Write hygiene** ([architecture.md](architecture.md))
- Rejects raw secrets by default (OpenAI/Anthropic/AWS/GitHub/Slack tokens, Mayinsa
  `mayinsa_ak_*` agent keys, JWTs,
  `postgres://` URLs, long hex, private keys) — override only with `allow_sensitive`.
  Board trail notes (`fg_board_trail`) are capped at 240 chars and reject raw secrets
  unconditionally, render through `render.one_line` to neutralize forged provenance tags,
  and are always framed in packs as agent-origin coordination data (never owner
  instructions). Claiming requires a server-side agent handle (never a tool argument);
  stale lease takeovers and owner force-releases are audited in `fg_audit_log`.
- Rejects conversational cruft, over-long content, bare questions; metadata is size-
  capped (`METADATA_MAX_BYTES`).

**Data integrity & audit**
- Supersession is append-only (bi-temporal); nothing is destructively overwritten.
- `forget()` is a soft invalidation by default; hard delete (`hard=true`) is gated by
  `ALLOW_HARD_DELETE` and always writes an append-only `fg_audit_log` row first.
- **Forgetting withdraws the text everywhere it lives.** A forgotten item's old
  versions never come back in history search (`search_memory`) or `find_claims`, and neither do items
  that were merged into it (merges always point at the final item, so one hop finds
  them; every merge, a confirmed proposal included, re-points what was merged into its
  source). A hard delete purges those merged items too, and the links of everything it
  purges. A merged item can be forgotten on its own (it leaves the target's history),
  and an item already soft-forgotten can still be hard-deleted with everything merged
  into it, so a secret saved by mistake can always be purged.
- **An export file is the memory itself.** `mayinsa export` writes every version of
  every item it covers, forgotten ones and old versions included, with their provenance:
  keep it where the store itself would be kept. It leaves out the server's accounts,
  password hashes, sessions, OAuth state, hosted per-agent keys (`fg_agent_keys`),
  mutable operational coordination state (`fg_board`, `fg_board_trail`, `fg_notes`), the
  audit log (whose rows for purged items
  can quote a reason about what was withdrawn) and embeddings. A hard-deleted item is in
  no export made after the delete, but an older export still holds it: delete or
  re-make old exports after purging something sensitive. `import` checks the whole file
  before writing anything (format and version, every field, every reference, an end
  record that catches a cut-short copy), refuses a project that already holds memories
  unless `--replace` (which purges, audited, and is refused where
  `ALLOW_HARD_DELETE` is off), and keeps ids, statuses and provenance exactly as the
  file says: like a write's origin, a file's origin, client, author and status (a rule
  in force included) are its writer's word, so import only files you made.
- **The session-start hook pushes what `context()` would.** `mayinsa hook
  session-start` prints the bound project's rules in force (and the global ones) into
  every session the client starts, with the same provenance tags, so a rule's origin
  stays visible: agent-origin text is never shown as in force (proposals are only named)
  and a stored line that imitates a tag still ends with its real one. It reads the store
  only (no write but the surfacing stamp), writes nothing else, and keeps nothing: its
  output goes to the client, which saves output past its own limit to a file (Claude
  Code in the session's folder, Codex in a temporary folder); the hook stays under both
  clients' limits, so neither does. A folder
  bound to a project, or a `MAYINSA_PROJECT` in the environment, decides which project's
  rules a session receives; an unbound folder receives the user's global rules.
- **`install` writes the user's agent-client settings, and nothing about trust.**
  `mayinsa install claude-code|codex` changes the current user's own files only
  (`~/.claude.json`, `~/.claude/settings.json`, `~/.codex/config.toml`,
  `~/.codex/hooks.json`, or under `CLAUDE_CONFIG_DIR`/`CODEX_HOME`), and in them only
  its own entries (a server or hook that starts the `mayinsa` executable with exactly
  its own arguments; a user's command that merely runs it stays theirs): the memory
  server and the session-start hook, which start the absolute path of the command it was
  run as. It shows them before writing, asks unless `--yes`, never prints another entry
  of those files (a server's headers can hold a token), refuses rather than replaces a
  server of the same name it didn't write, keeps a copy of each file it changes beside it
  (`.mayinsa-install.bak`; that copy and every file install writes are created
  readable by the user only from their first byte on Linux and macOS, since
  `~/.claude.json` can hold tokens; on Windows they take their folder's permissions, as
  the files beside them do; a replaced file keeps its mode, but a Windows ACL set on
  that one file, not its folder, isn't carried to the new file), and never approves a
  hook or a folder: the user does that in the client
  (Claude Code's folder trust, Codex's `/hooks`). A hook runs with the user's rights at
  every session start, so the path it names must stay one only the user can write:
  install refuses a command in a one-off run's cache folder (`uvx`, `pipx run`), and a
  pipx or uv tool install lives in the user's own folders.
- **The local tool-call log holds counts, never memory.** A local MCP server
  (`mayinsa mcp`) appends one JSON line per tool call to `calls.jsonl` in the data
  directory:
  - the time, the tool, and the client's name, shortened as every read shows it;
  - the names, never the values, of the arguments set to something other than their
    defaults;
  - whether it failed: the error's kind (a core refusal's class, else `ToolError`),
    never its message;
  - its latency and the characters of a text answer;
  - counts of what it returned and what a budget or cap left out.

  No summary, body, query, hint, project name or argument value is written. A call the
  SDK refuses before the tool runs (an unknown tool, malformed arguments) is not logged.
  The file rotates at 1 MiB, keeping three older files; a file another program holds
  open is left in place and rotated on a later call. Sessions share it under an OS lock,
  and a call gives up its line rather than wait more than a quarter second for it.
  `CALL_LOG=off` turns it off. The hosted server keeps no such file.
- **A Markdown tree publishes memory to the repository's readers.** `mayinsa export
  --markdown` writes the live items of the projects it is given (by default only the
  folder's bound project, never every project) with their bodies, metadata and
  provenance. Commit it only where everyone who can read the repository may read that
  memory. Forgetting an item removes its file from the next export, but every commit
  that held it still does: withdrawing it from there means rewriting the repository's
  history. Stored text can't change a file's structure (front matter is quoted, bodies
  are fenced longer than any backtick run in them, index lines escape inline Markdown).
  The export writes, overwrites and removes only paths of its own layout (never another
  file in the folder), never follows a symlink or junction out of it, and refuses a
  repository's root and a folder whose index.md isn't its own. A `--check` in CI needs
  read access to the store; on a hosted server, prefer exporting a workspace JSONL copy
  and checking against a local SQLite import. A tree that holds
  a project the export doesn't name is refused, so naming one project never deletes
  another's files.
- **Cursors carry no authority.** A `list`/`get` cursor is unsigned JSON the client
  holds: where a listing stopped and when it began. It is tied to its project and
  filters (a cursor from another listing is refused), bounded (64 KiB, the JSON
  decoder's own nesting limit), and every value in it is type-checked before it reaches
  SQL as a bound parameter; anything this server can't have made is refused in words. A
  forged cursor can at most skip to another point of a listing the caller could already
  read. A listing whose project was restored from an export since it began refuses its
  cursors (the restored items carry the file's older times).
- **A setting that can't be used is said, never silently replaced:** a number that isn't
  one falls back to its default and an unknown on/off word reads as off, as before, and
  the server logs each (`setting: ...` at startup); a local client also names keys in
  its `config.env` that it doesn't read (a misspelling).
- No secrets in the DB or logs (`config.redacted()` reduces them to set/unset).
- **Attribution comes from the credential, never from tool arguments.** The auth
  middleware resolves the caller once per request (`user:<id>` for an OAuth JWT's
  subject, `agent-key:<id>` for a hosted per-agent key, `token` for the static bearer,
  plus the client: an OAuth connector as
  `<registered name> (<client_id>)`, the name for reading and the id for tracing and
  revoking the registration, else the User-Agent; the dashboard and CLI record their own
  names, which no other caller can take) and carries it in a contextvar (`identity.py`).
  A version written with no known client records none. Writes record it as
  `created_by`, `client` and (when pinned on the caller) `agent`, and forgets/deletes as
  the audit `actor`, so the model cannot claim to be someone else or spoof another agent's
  handle. A batch write (`remember(entries=[...])`) is no way
  around this: an entry may set only its own content fields (`memories.ENTRY_FIELDS`),
  and one naming anything else (`created_by`, `agent`, `source`...) is rejected by name.
- **Write origin is advisory, and only ever lowers authority.** A write's `origin` says
  who directed it: `user` (the default) or `agent` for something the agent inferred on
  its own. Only the user puts a rule in force: an agent's rule is stored `proposed` and
  never pins, and an agent can't activate a rule, nor change the text, status, scope, key,
  metadata or fields of a rule the user set or retired, nor merge it away into another
  item, through `remember` or `update` (it may add detail to an active rule; a different
  rule for the same key is kept beside an active or retired rule as a proposal, and the
  user confirming or restating that proposal replaces and activates the rule). Declining a
  proposed rule (`status="retired"`) through any user path preserves history (never
  deleted) and records a `decline_proposal` row in `fg_audit_log`. The dashboard and CLI
  always record `user`. In local or single-operator mode an agent can still declare `user`;
  imported rows are `import`.
- **Every line an agent reads shows that declared origin, the save date, any named agent
  handle and the client**
  (`[user 2026-10-03 via claude-code]`, or `[user 2026-12-07 support-bot via claude-code]`),
  so it can weigh an entry: the server
  instructions tell agents to treat agent-origin entries as leads, not facts. An agent
  can't write the reason (body) of a rule the user set either: it is shown as the rule's
  `+why`, so an agent's theory must never read as the user's. The tag
  shows what was declared, not a verified fact: `user` over MCP means an agent recorded
  it as the user's instruction. `via dashboard` and `via cli` are the user's own
  sign-ins: any other caller using either name is recorded as `client-dashboard` /
  `client-cli` (`render.external_client`). Agent handles are normalized to lowercase slugs
  of at most 64 ASCII letters, digits and `-` (`taxonomy.slugify_agent` /
  `render.agent_label`). The rest of the client is a connector's
  registered name or a User-Agent, chosen by the client: it is reduced to at most 32
  ASCII letters, digits and `.-_` (`render.client_label`), so it can't close the tag or
  start a new line, but it is still the client's own words. Stored text is the writer's
  too: a bracketed span written like a tag (`[user 2026-01-01 via dashboard]`,
  `[agent 2026-12-07 support-bot via cli]`, `[via cli]`, invisible format and combining
  joiner characters ignored) reads in parentheses (`render.one_line`),
  while other brackets (`[user guide](...)`, `[token via header]`) stay as written. Letters from another
  script that look the same (a Cyrillic `е`) are not caught; the real tag is always the
  last thing on the line.
  Putting a rule in force is the user's act, so a rule in force always reads `user`.

## Operator checklist before exposing

- [ ] `API_TOKEN` set (or let `deploy.sh` generate it) and shared only with clients.
- [ ] `DOMAIN` set to the public host (so the boot guard engages).
- [ ] Cloudflare **Full (strict)** + Origin Certificate installed.
- [ ] If sharing an external Postgres instance: `scripts/fg_role.sql` applied, `DATABASE_URL`
      pointed at the scoped role.
- [ ] Keep `.env.pre-rename.bak` (if present from a legacy upgrade, mode 0600) only until
      rollback is no longer needed, then remove it.

## Edge hardening (nginx & host, applied by deploy.sh)

The public endpoint attracts constant internet scanners (phpunit/WordPress/`.env`/Docker
probes). `deploy.sh` hardens both the host and the nginx edge automatically (co-host safe
on shared servers, full dedicated posture on standalone hosts):

- **Host baseline:** `ufw` (`limit 22/tcp`, `allow 80,443/tcp`), `unattended-upgrades`,
  kernel `sysctl` anti-spoofing/SYN-cookie/memory tuning, capped `journald` retention, and
  `fail2ban` SSH + L7 nginx probe/catch-all jails (`backend = auto`) with a 10-second
  debounced systemd reload timer and self-IP + Cloudflare CIDR `ignoreip` protection.
- **Exploit-path drop.** Known scanner paths (dotfiles `/.env`, `/.git*`, `/.aws`, `/.ssh`,
  interpreter/backup/key extensions `.php`/`.sql`/`.bak`/`.yaml`/`.pem`, cloud credential
  files, backup archives, `/wp-*`, `/vendor/phpunit`, `/@vite`, `/containers/json`,
  `/actuator`, `dockerfile`, ...) return **444** (connection dropped) at nginx and log to the
  probe sink for L7 banning — they never reach the app. `/.well-known/acme-challenge/` uses
  `^~` so ACME validation always outranks regex locations.
- **CDN posture & real client IP.** `deploy.sh` fetches Cloudflare's IP ranges with a
  committed fallback bundle (`deploy/cdn-realip-fallback/`) and classifies CDN posture
  (`behind` / `direct` / `unknown`): when `direct`, `CF-Connecting-IP` is NOT trusted
  (preventing header spoofing); when `behind` with no trust ranges, per-IP rate limiting,
  L7 denylist, and HTTP jails fail safe (disabled) rather than throttling or banning shared
  CDN edges. Verified on every deploy via `./deploy.sh --self-test`.
- **Per-IP request + connection limits** at the edge (returning `429`), plus the app's own
  token/IP limiter.
- **Optional Cloudflare Authenticated Origin Pulls (mTLS).** Set
  `CF_AUTHENTICATED_ORIGIN_PULL=true` in `.deploy.env`: `deploy.sh` fetches Cloudflare's
  origin-pull CA and enforces `ssl_verify_client on` fail-open only when `CDN_POSTURE=behind`.

### Lock the origin to Cloudflare (recommended, one-time, opt-in)

The above blunts abuse but the origin IP is still directly reachable. To make Cloudflare
the *only* path (so no one can hit the origin directly), pick one — neither is
auto-applied because both need an out-of-band step and can lock out a shared host:

- **Cloudflare Authenticated Origin Pulls (mTLS).** In the CF dashboard enable SSL/TLS ->
  Origin Server -> *Authenticated Origin Pulls*, then set
  `CF_AUTHENTICATED_ORIGIN_PULL=true` in `.deploy.env` and re-run `./deploy.sh`. `deploy.sh`
  fetches Cloudflare's origin-pull CA (`/etc/nginx/cloudflare-origin-pull-ca.pem`) and
  renders `ssl_client_certificate` / `ssl_verify_client on` fail-open only when
  `CDN_POSTURE=behind`, rejecting any TLS connection that isn't Cloudflare without
  conflicting with real-IP restoration.
- **Firewall to CF ranges.** Allow `80,443` only from Cloudflare's published ranges
  (`ufw`/nftables). Simplest, but it's a host-wide change on a shared box.

## OAuth / connector auth hardening

OAuth and hosted per-agent keys keep their state in Postgres. On a SQLite store
(`DATABASE_URL=sqlite:///…`) neither is served: no OAuth, agent-key or dashboard routes
are mounted, a JWT signed with the server's key or a `mayinsa_ak_*` token is refused, and
the static `API_TOKEN` is the only credential. The fail-closed boot guard applies the same
way. On Postgres with `OAUTH_ENABLED=false`, previously issued OAuth JWTs are refused at
once while hosted per-agent keys and the static `API_TOKEN` continue to work.

The OAuth 2.1 authorization server (`interfaces/oauth.py`) enforces:

- **Registration reads only what it understands.** `/register` answers metadata it
  can't read (an empty or non-JSON body, anything but a JSON object) with RFC 7591's
  `invalid_client_metadata` (400), never a server error.
- **Registered clients only.** `/authorize` rejects any `client_id` not created via DCR,
  and `redirect_uri` must exactly match one the client registered — no fallback that
  skips the allow-list. `redirect_uri` is validated by parsing (`urlsplit`), so
  `http://localhost.evil.com` / `http://localhost@evil.com` can't spoof a loopback host.
- **Explicit consent.** A signed-in browser gets a one-click consent screen (naming the
  client and its redirect target) the first time each client connects; only a client the
  user has already approved connects with zero clicks. There is no silent auto-grant.
- **No injection into the auth pages.** `client_name` is `html.escape`d and length-capped;
  every auth page ships `Content-Security-Policy` (`default-src 'none'`), `X-Frame-Options:
  DENY`, and `nosniff`.
- **Durable OAuth state.** Registrations, codes, pending flows, and refresh credentials
  live in `fg_oauth_state`; approvals live in `fg_oauth_approvals`. Opaque keys are
  SHA-256 digests, never raw tokens. Expired rows are swept, registrations are capped,
  and pending flows/codes are bounded. Codes are consumed by atomic DELETE; refresh
  rotation uses a row lock and one transaction. Refresh tokens are bound to the client
  and an active account, expire after 30 days of inactivity, and renew that window on use.
- **Shared board & agent-to-agent handoff notes (OWASP ASI06 / ASI07).** Mutable board state
  (`fg_board`, `fg_board_trail`) and short handoff notes (`fg_notes`) live outside `fg_memories`
  and are explicitly framed as untrusted agent-origin coordination data, never owner
  instructions. Sender/holder identity comes exclusively from server-side `Caller` credentials
  (never tool arguments; unnamed external MCP/OAuth/HTTP clients stamp `origin="agent"`, never
  `"user"`). Payloads are length-capped (240 chars for board notes, 400 chars for handoff
  notes), secret-checked with invisible/zero-width characters stripped, and rendered through
  `render.one_line()` to neutralize forged provenance tags. Handoff notes enforce SQL-backed
  per-sender rate limits (`30/hour` per project), active caps (`200`/project), bounded TTL
  (`1..168h`), recipient/sender/owner ack authorization, and full purge on item hard-delete.
- **Browser workspace.** `/app/api/*` requires an active account and an HttpOnly
  session cookie even in local development. Mutations require a session-bound CSRF
  header and reject cross-origin requests: on a public HTTPS deployment, an `Origin` must
  strictly match the normalized public `https://<DOMAIN>` issuer (plain `http://<DOMAIN>`
  is refused even when forwarded over loopback by nginx); local non-HTTPS runs also allow
  the URL the app was reached by. `Sec-Fetch-Site: cross-site` is refused. The session
  cookie is `mayinsa_session`; login forms use a separate nonce cookie (`mayinsa_login_csrf`).
  HTML and browser API responses use `Cache-Control: no-store`, a same-origin CSP,
  `frame-ancestors 'none'`, and `nosniff`. Memory content is rendered as text, never HTML.
  These cookies do not authenticate MCP or `/v1`. Revoking a connection deletes its
  refresh credentials and consent; issued access JWTs remain valid until expiry.
- **Separate signing key.** `JWT_SECRET` is generated distinctly from `API_TOKEN`
  (no hardcoded default), so holding the shared bearer secret does not let anyone forge
  session cookies or access tokens.
- **Throttled bootstrap.** `/authorize`, `/oauth/*`, `/register`, `/token`, `/signup` are
  IP-rate-limited (when Redis + a limit are configured); accounts equalize login timing and
  use an atomic insert-or-nothing signup (no enumeration via timing, no race-500).

## Account security, observability & durability

- **Email verification & password reset (`0016_account_security`):** Public self-serve
  signups verify ownership via 24h single-use SHA-256-hashed tokens sent over stdlib
  STARTTLS/SMTPS (`core/mailer.py`); link-scanner `GET` requests only preview confirmation
  forms while `POST` consumes tokens. Password resets bump `fg_users.session_version`,
  invalidating all active browser cookies and OAuth JWTs immediately, and delete all OAuth
  refresh tokens and codes for the user.
- **Lockout & throttling:** Failed logins and account deletions lock out atomically in SQL
  after `LOGIN_MAX_ATTEMPTS` attempts (`LOGIN_LOCKOUT_SECONDS`), while Redis rate limits
  auth POST routes (20/min/IP) and API traffic using trusted ASGI client IPs
  (`scope["client"]`, never raw client-spoofable headers).
- **Observability:** Structured JSON logs with per-request `X-Request-ID` (`LOG_FORMAT=json`).
- **Backups:** Automated daily verified `pg_dump` (`deploy.sh --backup-db`), optional offsite
  gzip upload, and scratch restore verification (`deploy.sh --restore-test`).
