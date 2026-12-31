# Deploying

`deploy.sh` is the **only** supported deploy path. It syncs the repo, gets the image,
backs up and migrates the database, starts the new release beside the live one, checks it,
and only then sends it the traffic. It is safe to re-run and fails fast on any error (never
add `|| true` to force a deploy through; a failing step is the signal, fix the cause).

## Prerequisites (once per host)

- Root or `sudo` access on Ubuntu 24.04 / Debian (`deploy.sh` installs Docker, Compose v2,
  `nginx`, `certbot`, `fail2ban`, `ufw`, and `unattended-upgrades` automatically if missing).
- Git access to your remote repository (see **Server git auth** below if using a private fork).
- Free loopback ports `8080`, `8081` (`GREEN_PORT`) and `5433` (the app's two slots and
  Postgres bind to `127.0.0.1` only; nginx is the public edge).

## First deploy

Point the domain (an A record) at the server, sign in with `ssh root@<its address>`, then:

```bash
mkdir -p /var/www && cd /var/www && git clone https://github.com/bomsn/mayinsa.git mayinsa && cd mayinsa
cp .env.example .env
nano .env                         # DOMAIN=memory.example.com ; save with Ctrl+O, Enter, Ctrl+X
./deploy.sh
```

Without `DOMAIN` the service only answers on the server itself. The passwords and tokens are
made for you. When the deploy is done:

1. Open `https://<your domain>/login?mode=signup` and make your account. For a server of your
   own, set `OPEN_SIGNUP=false` in `.env` afterwards and run `./deploy.sh`.
2. Connect your AI apps ([connecting.md](connecting.md)).
3. Fill the `CLOUDFLARE_BACKUP_` lines and run `./deploy.sh connect-backups`, so a copy of
   everything is kept outside ([database.md](database.md#backups)).
4. Fill `WATCH_EMAIL` and the `SMTP_` lines and run `./deploy.sh`, so the server writes to you
   when something breaks ([watching.md](watching.md)).

`deploy.sh` handles provisioning end to end:
1. Load optional `.deploy.env` defaults (explicit env vars and CLI flags always win), run
   the unprivileged nginx posture `--self-test`, and acquire an exclusive `flock` deploy
   lock (`/var/lib/mayinsa/deploy.lock`).
2. Load `.env`, made from `.env.example` when it is missing.
3. Install missing system packages (`docker.io`, `docker-compose-plugin` or Ubuntu's
   `docker-compose-v2`, `nginx`, `certbot`, `fail2ban`, `ufw`, `unattended-upgrades`,
   `logrotate`, `python3`, `cron`, optional brotli) and configure Docker json-file log
   rotation on fresh hosts.
4. On a brand-new server, generate a strong random `DB_PASSWORD` and pin it and
   `DB_VOLUME=mayinsa_pgdata` in `.env`.
5. Hard-reset to `${GITHUB_REMOTE}/${GITHUB_BRANCH}` (skip with `--no-git` / `SKIP_GIT_SYNC=1`),
   then **re-exec itself** once if `deploy.sh` changed in that sync (releasing the lock first).
6. Harden the host (`ufw` limit active SSH port(s) + allow 80/443, `sysctl` memory/network
   tuning, `journald` 200M cap, `logrotate` for deploy log, `unattended-upgrades`,
   `fail2ban` sshd + L7 nginx probe/catch-all jails with debounced 10s systemd reload timer,
   co-host safe).
7. On a public `DOMAIN` with no token, **generate `API_TOKEN` and `JWT_SECRET`** into `.env`
   and default `UVICORN_WORKERS=2` when unset.
8. Get the image of this commit: download it from `RELEASE_IMAGE` when that is set, or check
   RAM + swap headroom and build it here (`--full` for a no-cache rebuild).
9. Start Postgres, wait for health, take a verified **pre-migration DB dump** to `backups/`
   and, on the first deploy, a base backup (when using the bundled DB; the deploy stops if it
   can't), and apply schema migrations (additive only; advisory-locked).
10. Start the release in the free slot, check it, switch nginx to it, and settle
    **post-deploy migrations** ([Releases](#releases-and-the-way-back)).
11. **Provision the edge automatically** (unless `--no-edge` / `SKIP_EDGE=1`): refresh
    Cloudflare real-IP ranges (live, else the last ones, else those in the repository), detect CDN
    posture (`behind`/`direct`/`unknown`), render nginx with scanner sink, pooled keepalive
    upstream, optional `WWW_DOMAIN` 301 redirect, optional Cloudflare AOP mTLS, and Let's
    Encrypt or Origin TLS (`TLS_MODE=auto|letsencrypt|origin`). See [cloudflare-tls.md](cloudflare-tls.md).
12. Install operational crons (host local time): the nightly backup and its restore test
    (`02:30`, `--backup-db`), the database log to the outside copy (every 5 minutes,
    `--send-log`), per-minute unhealthy-container autoheal with log/probe evidence capture
    (`--heal-unhealthy`, which also stops the previous release when its time is over, and starts
    the live app when it is not running, whatever stopped it: to keep the site down on purpose,
    use `docker compose down`), weekly Cloudflare real-IP / Origin Pull CA refresh (`Sunday 04:15`,
    `--refresh-edge`), daily certbot renewal (`03:00`), and the look at everything each minute
    (`--watch`, [watching.md](watching.md)).

Host hardening (step 6) also locks the swap space: memory that does not fit is written there,
so a swap file is replaced by one opened with a random key at every start, which is never
written down. A swap partition, or a kernel that can't do it, is left alone with a warning.

## Releases and the way back

The app has two slots: `app` (port 8080) and `app-green` (`GREEN_PORT`, 8081). nginx sends
everything to one of them.

1. The new release starts in the free slot while the other one serves.
2. It has to say that it reaches the database and is the release that was asked for
   (`/ready`), show the sign-in page, refuse a stranger, and answer a signed-in app from the
   database. If it can't, it is stopped and the deploy ends: nobody met it.
3. nginx switches. If the site stops answering through nginx, it switches back by itself.
4. The previous release keeps running for `RETIRE_AFTER_SECONDS` (ten minutes), then stops.
   Data steps that remove something it needs wait until then ([upgrades.md](upgrades.md)).

A deploy that is cut off after the switch leaves the new release serving. The next deploy sees
what nginx uses and finishes the rest first.

```bash
./deploy.sh --dry-run          # what a deploy would do now: release, migrations, nginx changes
./deploy.sh --rollback         # the previous release again, in seconds while it still runs
./deploy.sh exec mayinsa projects   # a command inside whichever slot is live
```

Use `./deploy.sh exec` on a server, not `docker compose exec app`: `app` may be the slot that
is stopped. On a server with less than 2 GB of memory the new release starts with one process
and gets the rest once the previous one is stopped.

With a local `DOMAIN`, or `--no-edge` from the start, nginx is not this script's to switch.
The app is then replaced in place, with a gap of a few seconds, and put back if the new
release fails its checks.

When something is already broken, go to [bad-day.md](bad-day.md).

## The settings file

`./deploy.sh init` (also run by the first deploy) creates `.env` from `.env.example`, which says
what each line is for, and fills in the passwords and tokens. The service never reads another
settings file. Set `DATABASE_URL` yourself only to use a Postgres somewhere else.

## Routine deploys

```bash
cd /var/www/mayinsa && ./deploy.sh
```

## Knobs

What you normally set is in `.env`. The options below have safe defaults and most servers need
none of them; set per-host overrides in `.deploy.env`
(gitignored, see `.deploy.env.example`): `COMPOSE_FILE`, `SKIP_GIT_SYNC`,
`SKIP_EDGE`, `SKIP_HARDEN`, `SKIP_FIREWALL`, `GITHUB_REMOTE`/`GITHUB_BRANCH`,
`HEALTH_RETRIES`, `RELEASE_IMAGE`, `RELEASES_KEPT`, `RETIRE_AFTER_SECONDS`, `GREEN_PORT`,
`BACKUP_DIR`, `DB_BACKUP_RETENTION`, `TLS_MODE`,
`TLS_CERT_PATH`/`TLS_KEY_PATH`, `CF_AUTHENTICATED_ORIGIN_PULL`,
`ENABLE_CATCHALL`.

## Server git clone

Clone the repository directly into `/var/www/mayinsa` (one folder level, not nested):

```bash
cd /var/www && git clone https://github.com/bomsn/mayinsa.git mayinsa
```

For a private repository, give the server a key that may only read it:

```bash
ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519 && cat ~/.ssh/id_ed25519.pub
```

On GitHub, open the repository's Settings, then Deploy keys, then Add deploy key, and paste the
line it printed. Leave "Allow write access" off. Then clone with the address that begins with
`git@github.com:`.

## TLS / Cloudflare

See [cloudflare-tls.md](cloudflare-tls.md).
