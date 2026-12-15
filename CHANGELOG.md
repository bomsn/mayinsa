# Changelog

Notable changes to Mayinsa across releases.

## v0.2.0 (2026-12-15)

### Public Multi-Tenant Cloud, Security & Scaling

- **Multi-tenant Postgres isolation (`0015_tenant_scoping`, `0018_rls_hardening`, `2026_12_14_tenant_backfill`):** Added `owner_user_id` ownership, `FORCE ROW LEVEL SECURITY` across all 9 tenant tables via `SET LOCAL ROLE mayinsa_rls` (failing closed if ungranted), per-tenant project slug uniqueness (`fg_projects_owner_slug_uk`), `session_version` instant cookie/JWT invalidation on password change or account deactivation, `SECURITY DEFINER fg_oldest_xact_start()` for RLS snapshots, and SQLite single-workspace parity.
- **Public account lifecycle (`0016_account_security`):** Added self-serve signup (`OPEN_SIGNUP`), stdlib STARTTLS/SMTPS email verification and password reset (`core/mailer.py`, hashed single-use `fg_account_tokens`, link-scanner-safe confirmation forms, OAuth refresh-token revocation on reset), failed-login lockout, Redis auth/IP rate limiting (`allow_auth_ip` including `/verify-email` over trusted ASGI client IPs), dark CSP-safe 429 error pages, Free-Beta quotas (`25` projects, `10,000` live memories, `25` per-agent keys), one-click JSONL export, and GDPR account deletion.
- **Onboarding, pricing & legal pages:** Added a 3-step dashboard onboarding checklist, static `/pricing`, `/terms`, and `/privacy` pages, clean-URL routing, and Free Public Beta signup CTAs.
- **Scaling, observability & verified backups (`0017_hot_indexes`):** Enabled multi-worker `uvicorn` serving with startup worker validation, broken-connection recovery in `db.py`, single-query batched `tx.digests()`, partial active-tier GIN indexes (`fg_trgm_active`, `fg_tsv_active`, `fg_meta_active`), structured JSON logging with `X-Request-ID`, optional offsite gzip backup push, and `deploy.sh --restore-test`.

## v0.1.0 (2026-12-09)

### Core Memory Engine, Coordination, Evals & Self-Provisioning Deploy

- **Push-first deterministic core & 9 MCP tools:** `PROJECT -> NICHE -> TYPE` model over Postgres (`fg_*`) and local SQLite parity (`DATABASE_URL`), bi-temporal item versioning (`#n` item numbers, provenance tags, `+why` bodies), write-hygiene validation gates, keyset-paged `list` with ROI sorting, token-budgeted `get` and `context()`, deprecated alias compatibility, HTTP `/v1/*` API, and Typer CLI.
- **Agent identity, proposals & hosted per-agent keys (`0011`, `0012`):** Server-side agent handles (`Caller.agent`) and default departments (`Caller.default_niche`), weekly `proposals` review digest grouped by department and agent with audited decline (`retired` authority guard), and SHA-256 hashed per-agent keys (`mayinsa_ak_*`) with instant revocation and Dashboard setup snippets.
- **Shared coordination board & handoff notes (`0013`, `0014`):** Atomic compare-and-swap task leases with auto-renewal and stale takeover, workflow stages (`open`, `in_progress`, `blocked`, `done`, `dropped`), capped trails, bounded agent-to-agent handoff notes framed as untrusted agent-origin data (OWASP ASI06/ASI07), and optional mid-session `mayinsa hook check` alongside `SessionStart` hooks.
- **Local CLI install & export/import:** `mayinsa install claude-code|codex` (MCP server + `SessionStart` hook, `--check`, `--remove`, `mayinsa doctor`), format v2 JSONL `export`/`import`, deterministic `--markdown` export with `--check`, and call latency logging (`calls.jsonl`, off in server mode).
- **Published retrieval benchmark (`evals/`):** Reproducible deterministic 1-month and 6-month multi-agent benchmark suites across SQLite and Postgres (`evals/results/RETRIEVAL.md`), plus pre-registered agent evaluation protocol (`evals/PREREGISTRATION.md`).
- **Brand identity, static site & self-provisioning `deploy.sh`:** Geometric SVG mark, static editorial landing site (`site/`), idempotent Ubuntu/Debian setup (Docker, Compose v2, nginx, Certbot/Origin TLS, fail2ban L7 probe jails, ufw, sysctl, Cloudflare real-IP trust + optional AOP mTLS, automated daily `--backup-db`, weekly `--refresh-edge`, and `--heal-unhealthy`).
- **Licensing (`FSL-1.1-ALv2`):** Source-available under the Functional Source License 1.1 with Apache-2.0 future conversion (`Falako Ltd`).
