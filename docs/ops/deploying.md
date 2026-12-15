# Deploying

`deploy.sh` is the **only** supported deploy path. It syncs the repo, builds the
image, backs up + migrates the DB, and (re)starts the stack. It is idempotent —
safe to re-run — and fails fast on any error (never add `|| true` to force a deploy
through; a failing step is the signal, fix the cause).

## Prerequisites (once per host)

- Root or `sudo` access on Ubuntu 24.04 / Debian (`deploy.sh` installs Docker, Compose v2,
  `nginx`, `certbot`, `fail2ban`, `ufw`, and `unattended-upgrades` automatically if missing).
- Git access to your remote repository (see **Server git auth** below if using a private fork).
- Free loopback ports `8080` and `5433` (the app and Postgres bind to `127.0.0.1` only;
  nginx is the public edge).

## First deploy

```bash
cd /var/www/mayinsa               # the repo root
cp .env.example .env              # deploy.sh also creates this automatically on first run
# edit .env: set DOMAIN=memory.example.com  (API_TOKEN, JWT_SECRET, and DB_PASSWORD are auto-generated)
./deploy.sh
```

`deploy.sh` handles provisioning end to end:
1. Load optional `.deploy.env` defaults (explicit env vars and CLI flags always win), run
   the unprivileged nginx posture `--self-test`, and acquire an exclusive `flock` deploy
   lock (`/var/lib/mayinsa/deploy.lock`).
2. Load `.env` (auto-created + seeded from `.env.example` and optional `PARENT_ENV` if
   missing) and normalize any legacy `FG_` keys ([Legacy upgrades](#legacy-upgrades)).
3. Install missing system packages (`docker.io`, `docker-compose-plugin` or Ubuntu's
   `docker-compose-v2`, `nginx`, `certbot`, `fail2ban`, `ufw`, `unattended-upgrades`,
   `logrotate`, `python3`, `cron`, optional brotli) and configure Docker json-file log
   rotation on fresh hosts.
4. Pin bundled database settings: preserve any existing legacy `*_fg_pgdata` volume via
   `scripts/deploy_adopt.sh`, or generate a strong random `DB_PASSWORD` and pin
   `DB_VOLUME=mayinsa_pgdata` on brand-new servers.
5. Hard-reset to `${GITHUB_REMOTE}/${GITHUB_BRANCH}` (skip with `--no-git` / `SKIP_GIT_SYNC=1`),
   then **re-exec itself** once if `deploy.sh` changed in that sync (releasing the lock first).
6. Harden the host (`ufw` limit active SSH port(s) + allow 80/443, `sysctl` memory/network
   tuning, `journald` 200M cap, `logrotate` for deploy log, `unattended-upgrades`,
   `fail2ban` sshd + L7 nginx probe/catch-all jails with debounced 10s systemd reload timer,
   co-host safe).
7. On a public `DOMAIN` with no token, **generate `API_TOKEN` and `JWT_SECRET`** into `.env`
   and default `UVICORN_WORKERS=2` when unset.
8. Check RAM + swap headroom (`assert_build_memory`) and build `app` then `compactor` serially
   (`COMPOSE_BAKE=false`; use `--full` for a no-cache rebuild).
9. Start Postgres, wait for health, take a verified **pre-migration DB dump** to `backups/`
   (when using the bundled DB), and apply schema migrations (additive only; advisory-locked).
10. Start `app` + `compactor`, verify `/health` returns `{"status":"ok"}`, and settle
    **post-deploy migrations** (logged cleanly, retries on next deploy if unsettled).
11. **Provision the edge automatically** (unless `--no-edge` / `SKIP_EDGE=1`): refresh
    Cloudflare real-IP ranges (live → cache → committed fallback bundle), detect CDN
    posture (`behind`/`direct`/`unknown`), render nginx with scanner sink, pooled keepalive
    upstream, optional `WWW_DOMAIN` 301 redirect, optional Cloudflare AOP mTLS, and Let's
    Encrypt or Origin TLS (`TLS_MODE=auto|letsencrypt|origin`). When
    `STATIC_SITE_DOMAIN` (and optional `STATIC_SITE_WWW`) is set in `.deploy.env` for a
    split-host deployment (e.g. `DOMAIN=app.mayinsa.com` + `STATIC_SITE_DOMAIN=mayinsa.com`),
    `deploy.sh` also syncs `site/` with `?v=<sha256>` cache-busting and renders a hardened
    coexisting nginx vhost (`${SITE_NAME}-site.conf`). See [cloudflare-tls.md](cloudflare-tls.md).
12. Install operational crons (host local time): daily verified Postgres backup (`02:30`,
    `--backup-db`), per-minute unhealthy-container autoheal with log/probe evidence capture
    (`--heal-unhealthy`), weekly Cloudflare real-IP / Origin Pull CA refresh (`Sunday 04:15`,
    `--refresh-edge`), and daily certbot renewal (`03:00`).

Run `./deploy.sh --restore-test` anytime to verify the latest `daily-*.sql` dump restores
cleanly into a temporary scratch Postgres database.

## Optional `.env` seeding

`./deploy.sh init` (also run automatically on first deploy) creates `.env` from
`.env.example`. When `PARENT_ENV=/path/to/host/.env` is passed explicitly, empty shared
values (`EMAIL → LETSENCRYPT_EMAIL`, `REDIS_URL`) are copied once into this service's own
`.env`: the running service never reads another settings file. `DATABASE_URL` is left empty
when using bundled Postgres — set it only to connect an external Postgres instance.

## Routine deploys

```bash
cd /var/www/mayinsa && ./deploy.sh        # syncs branch, rebuilds, migrates, restarts
```

## Legacy upgrades

For older installations deployed prior to the Mayinsa package layout, `scripts/deploy_adopt.sh`
idempotently migrates `.env` keys (`FG_X` → `X`, backing up to `.env.pre-rename.bak` mode
`0600`), pins existing `<project>_fg_pgdata` volume/role/database names so upgrades never
create an empty volume, and retires the legacy nginx vhost once the new vhost passes
`nginx -t`. Existing installations using `fg_*` tables and `foreground_app` grants remain
supported automatically.

## Knobs

All options are env vars with safe defaults; set per-host overrides in `.deploy.env`
(gitignored, see `.deploy.env.example`): `COMPOSE_FILE`, `WITH_EMBEDDINGS`, `SKIP_GIT_SYNC`,
`SKIP_EDGE`, `SKIP_HARDEN`, `SKIP_FIREWALL`, `GITHUB_REMOTE`/`GITHUB_BRANCH`,
`HEALTH_RETRIES`, `BACKUP_DIR`, `DB_BACKUP_RETENTION`, `TLS_MODE`,
`TLS_CERT_PATH`/`TLS_KEY_PATH`, `CF_AUTHENTICATED_ORIGIN_PULL`,
`REDIRECT_HTTP_TO_HTTPS`, `ENABLE_CATCHALL`, `STATIC_SITE_DOMAIN`, `STATIC_SITE_WWW`.

## Server git clone

Clone the repository directly into `/var/www/mayinsa` (one folder level, not nested):

```bash
cd /var/www && git clone https://github.com/bomsn/mayinsa.git mayinsa
```

If deploying from a private fork over SSH, configure a read-only SSH deploy key in
`~/.ssh/config` and clone using that remote URL.

## TLS / Cloudflare

See [cloudflare-tls.md](cloudflare-tls.md).
