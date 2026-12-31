# shellcheck shell=bash
# The look at the server every minute (deploy/watch.py). Sourced by deploy.sh.

WATCH_EMAIL="${WATCH_EMAIL:-}"         # who is written to when something breaks
WATCH_PING_URL="${WATCH_PING_URL:-}"   # an outside service that notices when this server goes silent
WATCH_DAILY_HOUR="${WATCH_DAILY_HOUR:-7}"
WATCH_CRON_FILE="${WATCH_CRON_FILE:-/etc/cron.d/${SITE_NAME}-watch}"

watch_server() { # looks once, and says what it found
  mkdir -p "${STATE_DIR}"
  load_slot_state
  local site="" backups=1
  is_local_domain "${DOMAIN:-localhost}" || site="https://${DOMAIN}/health"
  is_external_db && backups=0
  env SITE_NAME="${SITE_NAME}" STATE_DIR="${STATE_DIR}" BACKUP_DIR="${BACKUP_DIR}" \
      CLOUDFLARE_BACKUP_BUCKET="${CLOUDFLARE_BACKUP_BUCKET:-}" WATCH_BACKUPS="${backups}" WATCH_SITE="${WATCH_SITE-${site}}" \
      WATCH_PORT="$(slot_port "${ACTIVE_SLOT:-blue}")" WATCH_EMAIL="${WATCH_EMAIL}" \
      WATCH_PING_URL="${WATCH_PING_URL}" WATCH_DAILY_HOUR="${WATCH_DAILY_HOUR}" \
      WATCH_ADDRESS="$(grep -m1 -E '^[0-9.]+$' "${SELF_IPS_CACHE}" 2>/dev/null || true)" \
      WATCH_HELP="cd ${PROJECT_DIR} && ./deploy.sh --watch" \
      python3 "${SCRIPTS_DIR}/deploy/watch.py"
}

install_watch_cron() {
  cat > "${WATCH_CRON_FILE}" <<EOF
# Looks at the server and writes to WATCH_EMAIL when something breaks. Managed by deploy.sh.
* * * * * root bash ${PROJECT_DIR}/deploy.sh --watch >/dev/null 2>&1 || logger -t ${SITE_NAME}-cron "the look at the server failed"
EOF
  chmod 644 "${WATCH_CRON_FILE}" 2>/dev/null || true
  [ -z "${WATCH_EMAIL}" ] || [ -n "${SMTP_HOST:-}" ] \
    || warn "WATCH_EMAIL is set and nothing can be sent: set SMTP_HOST in .env"
  [ -n "${WATCH_EMAIL}" ] || warn "nobody is told when something breaks: set WATCH_EMAIL in .env"
  [ -n "${WATCH_PING_URL}" ] || warn "a server that is gone cannot say so: set WATCH_PING_URL in .env (docs/ops/watching.md)"
}
