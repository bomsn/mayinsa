# Mayinsa docs

Reference docs for operating and understanding Mayinsa — the push-first memory service for AI agents (MCP + HTTP + CLI over one deterministic core).

Start with the top-level [README](../README.md) for an overview and local quickstart.

## Contents

- **[architecture.md](architecture.md)** — the push-first design, the `PROJECT → NICHE → TYPE` taxonomy, the deterministic write/read paths, and key architectural choices.
- **[security.md](security.md)** — threat model and security controls (multi-tenant RLS, auth, session revocation, DB isolation, rate limits, audit, write hygiene, backups).
- **[image-profile.md](image-profile.md)** — design tokens, typography, SVG mark, and UI interaction rules.
- **ops/**
  - **[deploying.md](ops/deploying.md)** — `deploy.sh`, prerequisites, first-run provisioning, routine deploys, and legacy upgrades.
  - **[cloudflare-tls.md](ops/cloudflare-tls.md)** — running behind Cloudflare: origin cert, Full (strict), real client IP, timeouts.
  - **[database.md](ops/database.md)** — bundled vs shared Postgres, the `fg_` prefix, least-privilege roles, migrations, and backups.
  - **[migrations.md](ops/migrations.md)** — the two-stage (schema / post-deploy) migration contract and how to write each kind.
  - **[connecting.md](ops/connecting.md)** — how agents connect over MCP, per-agent keys, local stdio mode, and hooks.
