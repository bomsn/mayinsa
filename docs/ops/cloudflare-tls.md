# TLS & Cloudflare (automated)

`./deploy.sh` provisions the nginx edge and TLS certificates automatically and idempotently:

- installs `nginx` + `certbot` if missing (reuses existing packages when present),
- renders and installs the Mayinsa nginx vhost (`/etc/nginx/sites-available/mayinsa.conf`;
  overridable via `SITE_NAME`),
- obtains a **Let's Encrypt** certificate via certbot **webroot** (`/var/www/letsencrypt`,
  which works behind Cloudflare proxy on port 80), skipping issuance when a valid cert
  with complete SANs already exists, or uses a provided Cloudflare Origin certificate when
  `TLS_MODE=origin`,
- installs daily certbot renewal (`/etc/cron.d/mayinsa-certbot-renew`) and weekly
  Cloudflare IP range refresh (`--refresh-edge`),
- reloads nginx cleanly.

When co-hosted alongside other sites on the same server, Mayinsa renders `listen 443 ssl http2;`
matching shared listener options cleanly without touching sibling site configurations or
certificates. Confirm `nginx -t` reports no warnings after changes.

## Cloudflare

Because the bootstrap vhost serves on both port 80 and 443, initial provisioning works
across Cloudflare SSL/TLS modes without redirect loops. Once TLS certificates are active,
set Cloudflare **SSL/TLS → Full (strict)** (and `REDIRECT_HTTP_TO_HTTPS=true` in `.deploy.env`)
so traffic between Cloudflare and the origin server is always encrypted and validated.

## If certbot cannot issue yet

If DNS is not yet pointing at the server or port 80 is blocked, `deploy.sh` keeps the HTTP
vhost running and logs a warning. Once DNS and firewall rules are fixed, re-running
`./deploy.sh` completes certificate issuance and promotes the full HTTPS configuration.

## Optional hardening

- Enable Cloudflare Authenticated Origin Pulls (mTLS) by setting
  `CF_AUTHENTICATED_ORIGIN_PULL=true` in `.deploy.env` and enabling AOP in Cloudflare
  (fail-open unless `CDN_POSTURE=behind`).
- Or firewall ports `80,443` to Cloudflare's published IP ranges on dedicated hosts.
- Real client IP restoration via nginx `ngx_http_realip_module` is configured automatically
  by `deploy.sh` with a committed fallback bundle (`deploy/cdn-realip-fallback/`).
