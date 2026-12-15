#!/usr/bin/env bash
# deploy.sh -- the ONLY supported deploy path for Mayinsa. Self-provisioning,
# idempotent, and portable across fresh VPS hosts (Ubuntu 24.04 / Debian) and
# existing or co-hosted servers.
#
# Fails fast on any real error (set -Eeuo pipefail + ERR trap). Do NOT add
# `|| true` to force a deploy through -- a failing step is the signal; fix the
# cause.
#
# Usage:
#   ./deploy.sh                  # full deploy + harden + edge (nginx + TLS)
#   ./deploy.sh init             # seed .env from .env.example + generate secrets
#   ./deploy.sh --full           # full no-cache Docker rebuild (--no-cache --pull)
#   ./deploy.sh --cached         # cached Docker rebuild (default)
#   ./deploy.sh --no-git         # skip git fetch/reset (deploy working tree)
#   ./deploy.sh --no-edge        # skip nginx/TLS provisioning
#   ./deploy.sh --no-harden      # skip firewall/sysctl/fail2ban host hardening
#   ./deploy.sh --self-test      # unprivileged nginx posture render self-test
#   ./deploy.sh --heal-unhealthy # restart unhealthy stack containers (cron)
#   ./deploy.sh --backup-db      # take verified bundled DB dump + prune (cron)
#   ./deploy.sh --restore-test   # scratch-restore latest dump and verify row counts
#   ./deploy.sh --refresh-edge   # refresh Cloudflare real-IP list & reload nginx
set -Eeuo pipefail

# Cron invokes this script with a minimal PATH; keep sbin binaries reachable.
export PATH="${PATH:-}:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$PROJECT_DIR"

# Literal KEY=VALUE loader (no `source`, tolerates CRLF, strips one quote pair).
# Mode "defaults" only sets variables not already provided by the caller's env.
load_env_file() {
  local file="$1" mode="${2:-override}" line key val
  [ -f "${file}" ] || return 0
  while IFS= read -r line || [ -n "${line}" ]; do
    line="${line%$'\r'}"
    case "${line}" in ''|'#'*) continue ;; esac
    case "${line}" in [A-Za-z_]*=*) ;; *) continue ;; esac
    key="${line%%=*}"; val="${line#*=}"
    case "${val}" in
      \"*\") val="${val#\"}"; val="${val%\"}" ;;
      \'*\') val="${val#\'}"; val="${val%\'}" ;;
    esac
    if [ "${mode}" = "defaults" ] && [ -n "${!key+x}" ]; then
      continue
    fi
    export "${key}=${val}"
  done < "${file}"
}

# Load per-host .deploy.env defaults BEFORE expanding derived paths or parsing
# CLI flags, so explicit env vars and CLI flags always win and SITE_NAME /
# STATE_DIR overrides in .deploy.env propagate to every derived path.
load_env_file "${PROJECT_DIR}/.deploy.env" defaults

# --- knobs (env-overridable; per-host defaults in .deploy.env) ---------------
SITE_NAME="${SITE_NAME:-mayinsa}"
COMPOSE_FILE="${COMPOSE_FILE:-docker-compose.yml}"
WITH_EMBEDDINGS="${WITH_EMBEDDINGS:-0}"
SKIP_GIT_SYNC="${SKIP_GIT_SYNC:-0}"
SKIP_EDGE="${SKIP_EDGE:-0}"
SKIP_HARDEN="${SKIP_HARDEN:-0}"
SKIP_FIREWALL="${SKIP_FIREWALL:-0}"
SYSTEM_PACKAGES="${SYSTEM_PACKAGES:-auto}"
NO_CACHE="${NO_CACHE:-no}"
HEALTH_RETRIES="${HEALTH_RETRIES:-30}"
GITHUB_REMOTE="${GITHUB_REMOTE:-origin}"
GITHUB_BRANCH="${GITHUB_BRANCH:-main}"

STATE_DIR="${STATE_DIR:-/var/lib/${SITE_NAME}}"
BACKUP_DIR="${BACKUP_DIR:-${PROJECT_DIR}/backups}"
DB_BACKUP_RETENTION="${DB_BACKUP_RETENTION:-14}"
DEPLOY_LOG="${DEPLOY_LOG:-/var/log/${SITE_NAME}-deploy.log}"
PARENT_ENV="${PARENT_ENV:-}"

WEBROOT="${WEBROOT:-/var/www/letsencrypt}"
NGINX_CONF="${NGINX_CONF:-/etc/nginx/nginx.conf}"
NGINX_SITES_DIR="${NGINX_SITES_DIR:-/etc/nginx/sites-enabled}"
NGINX_CONFD_DIR="${NGINX_CONFD_DIR:-/etc/nginx/conf.d}"
NGINX_SITE_AVAILABLE="${NGINX_SITE_AVAILABLE:-/etc/nginx/sites-available/${SITE_NAME}.conf}"
NGINX_SITE_ENABLED="${NGINX_SITE_ENABLED:-${NGINX_SITES_DIR}/${SITE_NAME}.conf}"
STATIC_SITE_DOMAIN="${STATIC_SITE_DOMAIN:-}"
STATIC_SITE_WWW="${STATIC_SITE_WWW:-}"
STATIC_SITE_SRC="${STATIC_SITE_SRC:-${PROJECT_DIR}/site}"
STATIC_SITE_ROOT="${STATIC_SITE_ROOT:-/var/www/${SITE_NAME}-site}"
NGINX_STATIC_SITE_AVAILABLE="${NGINX_STATIC_SITE_AVAILABLE:-/etc/nginx/sites-available/${SITE_NAME}-site.conf}"
NGINX_STATIC_SITE_ENABLED="${NGINX_STATIC_SITE_ENABLED:-${NGINX_SITES_DIR}/${SITE_NAME}-site.conf}"
CF_REALIP_CONF="${CF_REALIP_CONF:-/etc/nginx/${SITE_NAME}-cf-realip.conf}"
DENYLIST_CONF="${DENYLIST_CONF:-/etc/nginx/${SITE_NAME}-denylist.conf}"
AOP_CA_CONF="${AOP_CA_CONF:-/etc/nginx/cloudflare-origin-pull-ca.pem}"
CF_AOP_CA_URL="${CF_AOP_CA_URL:-https://developers.cloudflare.com/ssl/static/authenticated_origin_pull_ca.pem}"
CF_AUTHENTICATED_ORIGIN_PULL="${CF_AUTHENTICATED_ORIGIN_PULL:-false}"
ENABLE_CATCHALL="${ENABLE_CATCHALL:-auto}"
REDIRECT_HTTP_TO_HTTPS="${REDIRECT_HTTP_TO_HTTPS:-false}"

TLS_MODE="${TLS_MODE:-auto}"
TLS_CERT_PATH="${TLS_CERT_PATH:-/etc/ssl/${SITE_NAME}/origin.pem}"
TLS_KEY_PATH="${TLS_KEY_PATH:-/etc/ssl/${SITE_NAME}/origin.key}"

CRON_FILE="${CRON_FILE:-/etc/cron.d/${SITE_NAME}-certbot-renew}"
BACKUP_CRON_FILE="${BACKUP_CRON_FILE:-/etc/cron.d/${SITE_NAME}-db-backup}"
AUTOHEAL_CRON_FILE="${AUTOHEAL_CRON_FILE:-/etc/cron.d/${SITE_NAME}-autoheal}"
EDGE_CRON_FILE="${EDGE_CRON_FILE:-/etc/cron.d/${SITE_NAME}-edge-refresh}"
AUTOHEAL_EVIDENCE_DIR="${AUTOHEAL_EVIDENCE_DIR:-/var/log/${SITE_NAME}-autoheal}"
AUTOHEAL_EVIDENCE_KEEP="${AUTOHEAL_EVIDENCE_KEEP:-50}"
AUTOHEAL_STOP_SECONDS="${AUTOHEAL_STOP_SECONDS:-30}"

CF_IPS_V4_URL_DEFAULT="https://www.cloudflare.com/ips-v4"
CF_IPS_V6_URL_DEFAULT="https://www.cloudflare.com/ips-v6"
CF_IPS_V4_URL="${CF_IPS_V4_URL:-$CF_IPS_V4_URL_DEFAULT}"
CF_IPS_V6_URL="${CF_IPS_V6_URL:-$CF_IPS_V6_URL_DEFAULT}"
BUNDLED_CF_V4="${BUNDLED_CF_V4:-${PROJECT_DIR}/deploy/cdn-realip-fallback/cloudflare-ips-v4.txt}"
BUNDLED_CF_V6="${BUNDLED_CF_V6:-${PROJECT_DIR}/deploy/cdn-realip-fallback/cloudflare-ips-v6.txt}"
BUNDLED_REALIP_V4="${BUNDLED_REALIP_V4:-}"
BUNDLED_REALIP_V6="${BUNDLED_REALIP_V6:-}"
REALIP_HEADER_DEFAULT="CF-Connecting-IP"
REALIP_HEADER="${REALIP_HEADER:-$REALIP_HEADER_DEFAULT}"

SELF_PUBLIC_IPS="${SELF_PUBLIC_IPS:-}"
SELF_IPS_CACHE="${SELF_IPS_CACHE:-${STATE_DIR}/self-public-ips}"
HTTP_JAIL_FILTER="${SITE_NAME}-nginx-client"
NGINX_REQ_RATE="${NGINX_REQ_RATE:-20}"
NGINX_REQ_BURST="${NGINX_REQ_BURST:-40}"
NGINX_CONN_LIMIT="${NGINX_CONN_LIMIT:-40}"
NGINX_UPSTREAM_KEEPALIVE="${NGINX_UPSTREAM_KEEPALIVE:-16}"
BUILD_MEM_FLOOR_MB="${BUILD_MEM_FLOOR_MB:-400}"

ACTION="deploy"

# --- logging + trap ----------------------------------------------------------
_log_line() {
  local level="$1" msg="$2" ts
  [ -w "$(dirname "${DEPLOY_LOG}")" ] || [ -w "${DEPLOY_LOG}" ] || return 0
  ts="$(date -u '+%Y-%m-%dT%H:%M:%SZ' 2>/dev/null || echo '-')"
  { printf '[%s] [%s] %s\n' "$ts" "$level" "$msg" >> "${DEPLOY_LOG}"; } 2>/dev/null || true
}
log()  { printf '\033[1;34m==>\033[0m %s\n' "$*"; _log_line "INFO" "$*"; }
warn() { printf '\033[1;33m!!\033[0m %s\n'  "$*" >&2; _log_line "WARN" "$*"; }
die()  { printf '\033[1;31mxx\033[0m %s\n'  "$*" >&2; _log_line "FAIL" "$*"; exit 1; }
trap 'rc=$?; warn "deploy failed at line ${LINENO} (exit ${rc}): ${BASH_COMMAND}"' ERR

DEPLOY_SELF_PATH="$(readlink -f "$0" 2>/dev/null || echo "$0")"
DEPLOY_SELF_HASH_LAUNCH="$(sha256sum "$DEPLOY_SELF_PATH" 2>/dev/null | cut -d' ' -f1 || true)"

# --- CLI args ----------------------------------------------------------------
parse_args() {
  while [ $# -gt 0 ]; do
    case "$1" in
      init)             ACTION="init" ;;
      --full)           NO_CACHE="yes" ;;
      --cached)         NO_CACHE="no" ;;
      --no-git)         SKIP_GIT_SYNC="1" ;;
      --no-edge)        SKIP_EDGE="1" ;;
      --no-harden)      SKIP_HARDEN="1" ;;
      --self-test)      ACTION="self-test" ;;
      --heal-unhealthy) ACTION="heal" ;;
      --backup-db)      ACTION="backup-db" ;;
      --restore-test)   ACTION="restore-test" ;;
      --refresh-edge)   ACTION="refresh-edge" ;;
      --help|-h)
        cat <<USAGE
Usage: $0 [command|options]

Commands:
  (default)         Full deploy (packages, harden, sync, build, backup, migrate, up, edge, crons)
  init              Seed .env from .env.example and generate strong secrets
  --self-test       Run unprivileged nginx posture/render self-tests and exit
  --heal-unhealthy  Restart unhealthy containers in this stack (per-minute cron)
  --backup-db       Take a verified bundled Postgres dump and prune old dumps (daily cron)
  --restore-test    Restore latest backup to a scratch DB, verify tables/rows, and drop it
  --refresh-edge    Refresh Cloudflare real-IP ranges and reload nginx if changed

Options:
  --full            Force no-cache Docker rebuild (--no-cache --pull)
  --cached          Use Docker layer cache (default)
  --no-git          Skip git fetch/reset (deploy working tree as-is)
  --no-edge         Skip nginx/TLS provisioning
  --no-harden       Skip ufw/sysctl/journald/fail2ban host hardening
  --help, -h        Show this help
USAGE
        exit 0
        ;;
      *)
        die "unknown option: $1 (use --help)"
        ;;
    esac
    shift
  done
}

# --- core helpers ------------------------------------------------------------
retry() { # retry <attempts> <initial_delay_sec> -- cmd...
  local attempts=$1 delay=$2; shift 2; [ "${1:-}" = "--" ] && shift
  local n=1 rc=0
  while true; do
    if "$@"; then return 0; fi
    rc=$?
    if [ "$n" -ge "$attempts" ]; then
      warn "retry: '$*' failed after ${attempts}x (exit ${rc})"
      return "$rc"
    fi
    warn "retry: '$1' failed (exit ${rc}); attempt ${n}/${attempts}, sleeping ${delay}s"
    sleep "$delay"
    delay=$((delay * 2))
    n=$((n + 1))
  done
}

require_root() {
  [ "$(id -u)" -eq 0 ] || die "run as root (or via sudo)"
}

acquire_deploy_lock() { # acquire_deploy_lock [quiet]
  local mode="${1:-strict}"
  command -v flock >/dev/null 2>&1 || return 0
  mkdir -p "${STATE_DIR}"
  exec 9>>"${STATE_DIR}/deploy.lock"
  if [ "${mode}" = "quiet" ]; then
    flock -n -x 9 || exit 0
  elif ! flock -w 120 -x 9; then
    die "another ${SITE_NAME} deploy or maintenance operation is still running after 120s (${STATE_DIR}/deploy.lock)"
  fi
}

_strip_env_quotes() {
  local v="${1%$'\r'}"
  case "$v" in
    \"*\") v="${v#\"}"; v="${v%\"}" ;;
    \'*\') v="${v#\'}"; v="${v%\'}" ;;
  esac
  printf '%s' "$v"
}

upsert_env_var() { # upsert_env_var <key> <value>  (in ./.env)
  local key="$1" value="$2" f="${PROJECT_DIR}/.env" tmp
  (umask 077; [ -f "$f" ] || : > "$f")
  if grep -qE "^${key}=" "$f"; then
    tmp=$(umask 077; mktemp)
    ENV_K="$key" ENV_V="$value" awk 'BEGIN{FS="="} $1==ENVIRON["ENV_K"]{$0=ENVIRON["ENV_K"]"="ENVIRON["ENV_V"]} {print}' "$f" > "$tmp"
    mv "$tmp" "$f"
  else
    printf '%s=%s\n' "$key" "$value" >> "$f"
  fi
  chmod 600 "$f" || true
}

parent_get() { [ -f "$PARENT_ENV" ] || return 0; _strip_env_quotes "$(grep -E "^$1=" "$PARENT_ENV" 2>/dev/null | tail -1 | cut -d= -f2- || true)"; }
own_get()    { _strip_env_quotes "$(grep -E "^$1=" .env 2>/dev/null | tail -1 | cut -d= -f2- || true)"; }
pull_if_empty() { # pull_if_empty <parent_key> <own_key>
  [ -n "$(own_get "$2")" ] && return 0
  local v; v="$(parent_get "$1")"
  if [ -n "$v" ]; then
    upsert_env_var "$2" "$v"
    log "pulled ${2} from ${PARENT_ENV} (${1})"
  fi
}

gen_token() {
  openssl rand -hex 32 2>/dev/null || head -c32 /dev/urandom | od -An -tx1 | tr -d ' \n'
}

compose_project_name() {
  local project="${COMPOSE_PROJECT_NAME:-$(basename "$PROJECT_DIR")}"
  printf '%s' "$project" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-'
}

is_truthy() {
  case "$(printf '%s' "${1:-}" | tr '[:upper:]' '[:lower:]')" in
    1|true|yes|on) return 0 ;;
    *) return 1 ;;
  esac
}

is_local_domain() {
  case "${1:-localhost}" in
    localhost|127.0.0.1|::1|"") return 0 ;;
    *) return 1 ;;
  esac
}

is_external_db() {
  local url
  url="$(own_get DATABASE_URL)"
  [ -n "${url}" ] || return 1
  case "${url}" in
    *@db:*) return 1 ;;
    *) return 0 ;;
  esac
}

# A server deployed before the product's rename: its settings, database and edge.
# shellcheck source=scripts/deploy_adopt.sh
. "${PROJECT_DIR}/scripts/deploy_adopt.sh"

# --- init & fresh-server DB credentials --------------------------------------
init_env() {
  if [ ! -f .env ]; then
    [ -f .env.example ] || die "no .env.example to seed from"
    (umask 077; cp .env.example .env)
    chmod 600 .env || true
    log "created .env from .env.example"
  fi
  pull_if_empty EMAIL      LETSENCRYPT_EMAIL
  pull_if_empty REDIS_URL  REDIS_URL
  if [ -z "$(own_get API_TOKEN)" ]; then
    upsert_env_var API_TOKEN "$(gen_token)"
    log "generated API_TOKEN"
  fi
  if [ -z "$(own_get JWT_SECRET)" ]; then
    upsert_env_var JWT_SECRET "$(gen_token)"
    log "generated JWT_SECRET"
  fi
  log "init complete. Review .env, then run ./deploy.sh"
}

# On a brand-new server (no external DATABASE_URL, no pinned DB_PASSWORD/DB_VOLUME,
# and no pre-existing bundled Postgres volume), generate a strong random DB_PASSWORD
# and pin the bundled DB settings so a fresh install never boots with the default
# password or accidentally creates a second empty volume later.
# If docker is installed but unreachable (e.g. unprivileged `init`), skip pinning
# rather than risking clobbering/orphaning an existing volume we cannot inspect.
ensure_bundled_db_creds() { # ensure_bundled_db_creds [strict|init]
  local mode="${1:-strict}"
  [ -z "$(own_get DATABASE_URL)" ] || return 0
  [ -z "$(own_get DB_PASSWORD)" ] || return 0
  [ -z "$(own_get DB_VOLUME)" ] || return 0

  local vol="${SITE_NAME}_pgdata"
  local proj_vol; proj_vol="$(compose_project_name)_pgdata"
  if command -v docker >/dev/null 2>&1; then
    if ! docker info >/dev/null 2>&1; then
      if [ "${mode}" = "strict" ]; then
        die "docker daemon is not reachable; cannot inspect existing DB volumes safely"
      fi
      warn "docker daemon unreachable during init; skipping bundled DB credential pinning (will run on deploy)"
      return 0
    fi
    if docker volume inspect "$vol" >/dev/null 2>&1 || docker volume inspect "$proj_vol" >/dev/null 2>&1; then
      return 0
    fi
  fi

  local db_user db_name db_pass
  db_user="$(own_get DB_USER)"; [ -n "$db_user" ] || db_user="mayinsa"
  db_name="$(own_get DB_NAME)"; [ -n "$db_name" ] || db_name="mayinsa"
  db_pass="$(gen_token)"
  upsert_env_var DB_USER "$db_user"
  upsert_env_var DB_NAME "$db_name"
  upsert_env_var DB_PASSWORD "$db_pass"
  upsert_env_var DB_VOLUME "$vol"
  upsert_env_var DATABASE_URL "postgresql://${db_user}:${db_pass}@db:5432/${db_name}"
  log "generated strong bundled DB credentials and pinned DB_VOLUME=${vol} in .env"
}

# --- system packages (Ubuntu 24.04 + Debian portable) ------------------------
_apt_has_candidate() {
  local cand
  cand="$(apt-cache policy "$1" 2>/dev/null | awk '/Candidate:/{print $2}')"
  [ -n "$cand" ] && [ "$cand" != "(none)" ]
}

ensure_installed() { # ensure_installed <binary> <apt-package>
  command -v "$1" >/dev/null 2>&1 && return 0
  log "installing '$2' (provides '$1')"
  export DEBIAN_FRONTEND=noninteractive
  retry 3 5 -- apt-get update -y
  retry 3 5 -- apt-get install -y "$2"
  command -v "$1" >/dev/null 2>&1 || { warn "failed to install '$2'"; return 1; }
}

configure_docker_log_rotation() {
  # Only seed daemon.json on a fresh host; never overwrite an existing shared config.
  [ -f /etc/docker/daemon.json ] && return 0
  mkdir -p /etc/docker
  cat > /etc/docker/daemon.json <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "10m",
    "max-file": "3"
  }
}
EOF
  systemctl restart docker >/dev/null 2>&1 || true
  log "configured Docker json-file log rotation (10m x 3)"
}

ensure_critical_deps() {
  ensure_installed git git || die "git is required"
  ensure_installed curl curl || die "curl is required"
  ensure_installed openssl openssl || die "openssl is required"
  ensure_installed python3 python3 || warn "python3 unavailable"
  ensure_installed crontab cron || warn "cron unavailable"
  ensure_installed logrotate logrotate || true
  if [ "$SKIP_EDGE" != "1" ] && ! is_local_domain "${DOMAIN:-localhost}"; then
    ensure_installed nginx nginx || die "nginx is required for public edge"
    if [ "${TLS_MODE}" != "origin" ]; then
      ensure_installed certbot certbot || warn "certbot unavailable"
    fi
  fi
  if [ "$SKIP_HARDEN" != "1" ]; then
    ensure_installed fail2ban-client fail2ban || warn "fail2ban unavailable"
    if [ "$SKIP_FIREWALL" != "1" ] && _apt_has_candidate ufw; then
      ensure_installed ufw ufw || warn "ufw unavailable"
    fi
  fi
}

ensure_packages() {
  command -v apt-get >/dev/null 2>&1 || return 0
  local marker="${STATE_DIR}/.packages-installed"
  if [ "${SYSTEM_PACKAGES}" != "always" ] && [ -f "${marker}" ] \
     && command -v docker >/dev/null 2>&1 && docker compose version >/dev/null 2>&1; then
    ensure_critical_deps
    return 0
  fi

  log "ensuring system packages"
  export DEBIAN_FRONTEND=noninteractive
  retry 3 5 -- apt-get update -y

  local pkgs=(git curl openssl ca-certificates logrotate python3)
  command -v crontab >/dev/null 2>&1 || pkgs+=(cron)

  if ! command -v docker >/dev/null 2>&1; then
    pkgs+=(docker.io)
  fi
  if ! docker compose version >/dev/null 2>&1; then
    # Ubuntu 24.04 ships docker-compose-v2; Docker's apt repo ships docker-compose-plugin.
    if _apt_has_candidate docker-compose-plugin; then
      pkgs+=(docker-compose-plugin)
    elif _apt_has_candidate docker-compose-v2; then
      pkgs+=(docker-compose-v2)
    else
      die "neither docker-compose-plugin nor docker-compose-v2 is available via apt"
    fi
  fi

  if [ "$SKIP_EDGE" != "1" ] && ! is_local_domain "${DOMAIN:-localhost}"; then
    pkgs+=(nginx)
    [ "${TLS_MODE}" != "origin" ] && pkgs+=(certbot)
  fi
  if [ "$SKIP_HARDEN" != "1" ]; then
    pkgs+=(fail2ban unattended-upgrades)
    [ "$SKIP_FIREWALL" != "1" ] && _apt_has_candidate ufw && pkgs+=(ufw)
  fi

  retry 3 5 -- apt-get install -y "${pkgs[@]}"
  systemctl enable --now docker >/dev/null 2>&1 || true
  configure_docker_log_rotation

  if [ "$SKIP_EDGE" != "1" ] && ! is_local_domain "${DOMAIN:-localhost}"; then
    if ! dpkg -s libnginx-mod-brotli >/dev/null 2>&1 && _apt_has_candidate libnginx-mod-brotli; then
      apt-get install -y libnginx-mod-brotli >/dev/null 2>&1 \
        && log "installed libnginx-mod-brotli" \
        || log "libnginx-mod-brotli unavailable; using gzip"
    fi
  fi

  mkdir -p "${STATE_DIR}"
  date -u '+%Y-%m-%dT%H:%M:%SZ' > "${marker}"
}

# --- CDN real-IP, posture, AOP mTLS, self-IP helpers -------------------------
_cf_cidrs() {
  grep -oE 'set_real_ip_from [^;]+' "${CF_REALIP_CONF}" 2>/dev/null \
    | awk '{print $2}' | tr '\n' ' ' || true
}

_filter_public_ips() {
  [ "$#" -gt 0 ] || return 0
  command -v python3 >/dev/null 2>&1 || return 0
  python3 - "$@" <<'PY' 2>/dev/null || true
import sys, ipaddress
seen, out = set(), []
for a in sys.argv[1:]:
    a = a.strip()
    if not a:
        continue
    try:
        ip = ipaddress.ip_address(a)
    except ValueError:
        continue
    if ip.is_global and str(ip) not in seen:
        seen.add(str(ip))
        out.append(str(ip))
print(" ".join(out))
PY
}

derive_self_public_ips() {
  local candidates="" public echoed
  candidates+=" $(ip -o -4 addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | tr '\n' ' ' || true)"
  candidates+=" $(ip -o -6 addr show scope global 2>/dev/null | awk '{print $4}' | cut -d/ -f1 | tr '\n' ' ' || true)"
  candidates+=" $(ip route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)"
  candidates+=" $(ip -6 route get 2606:4700:4700::1111 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}' || true)"
  # shellcheck disable=SC2086
  public=$(_filter_public_ips ${candidates} ${SELF_PUBLIC_IPS//,/ })

  if [ -z "${public}" ]; then
    echoed=$(curl -fsSL --max-time 4 https://www.cloudflare.com/cdn-cgi/trace 2>/dev/null \
      | awk -F= '/^ip=/{print $2}' || true)
    # shellcheck disable=SC2086
    public=$(_filter_public_ips ${echoed} ${SELF_PUBLIC_IPS//,/ })
  fi
  if [ -z "${public}" ] && [ -f "${SELF_IPS_CACHE}" ]; then
    public=$(cat "${SELF_IPS_CACHE}" 2>/dev/null || true)
  fi
  if [ -n "${public}" ]; then
    mkdir -p "${STATE_DIR}" 2>/dev/null || true
    printf '%s\n' "${public}" > "${SELF_IPS_CACHE}" 2>/dev/null || true
    echo "${public}"
  fi
}

_extract_cidrs_v4() {
  printf '%s\n' "$1" | tr -s ', \t\r\n' '\n' | grep -E '^[0-9]{1,3}(\.[0-9]{1,3}){3}/[0-9]{1,2}$' || true
}

_extract_cidrs_v6() {
  printf '%s\n' "$1" | tr -s ', \t\r\n' '\n' | grep -E '^[0-9a-fA-F:]+:[0-9a-fA-F:]*/[0-9]{1,3}$' || true
}

# Fetch Cloudflare IP ranges with safe fallback priority:
#   live fetch (valid v4 AND v6) -> existing cached file with ranges ->
#   committed fallback bundle (valid v4 AND v6) -> inert.
update_cloudflare_realip() {
  local tmp raw_v4="" raw_v6="" cidrs_v4="" cidrs_v6="" src="" bundle_v4="" bundle_v6=""
  mkdir -p "$(dirname "${CF_REALIP_CONF}")"

  if [ -s "${BUNDLED_REALIP_V4}" ] && [ -s "${BUNDLED_REALIP_V6}" ]; then
    bundle_v4="${BUNDLED_REALIP_V4}"; bundle_v6="${BUNDLED_REALIP_V6}"
  elif [ "${CF_IPS_V4_URL}" = "${CF_IPS_V4_URL_DEFAULT}" ] \
    && [ "${CF_IPS_V6_URL}" = "${CF_IPS_V6_URL_DEFAULT}" ] \
    && [ "${REALIP_HEADER}" = "${REALIP_HEADER_DEFAULT}" ]; then
    bundle_v4="${BUNDLED_CF_V4}"; bundle_v6="${BUNDLED_CF_V6}"
  fi

  if raw_v4=$(curl -fsSL --max-time 10 --retry 2 --retry-delay 2 "${CF_IPS_V4_URL}" 2>/dev/null) \
     && raw_v6=$(curl -fsSL --max-time 10 --retry 2 --retry-delay 2 "${CF_IPS_V6_URL}" 2>/dev/null); then
    cidrs_v4="$(_extract_cidrs_v4 "${raw_v4}")"
    cidrs_v6="$(_extract_cidrs_v6 "${raw_v6}")"
    if [ -n "${cidrs_v4}" ] && [ -n "${cidrs_v6}" ]; then
      src="live ranges (${CF_IPS_V4_URL})"
    fi
  fi

  if [ -z "${src}" ] && [ -f "${CF_REALIP_CONF}" ] && grep -q '^set_real_ip_from' "${CF_REALIP_CONF}" 2>/dev/null; then
    warn "CDN IP fetch failed or returned invalid CIDRs; keeping existing ${CF_REALIP_CONF}"
    return 0
  fi

  if [ -z "${src}" ] && [ -s "${bundle_v4}" ] && [ -s "${bundle_v6}" ]; then
    raw_v4="$(grep -vE '^[[:space:]]*(#|$)' "${bundle_v4}" || true)"
    raw_v6="$(grep -vE '^[[:space:]]*(#|$)' "${bundle_v6}" || true)"
    cidrs_v4="$(_extract_cidrs_v4 "${raw_v4}")"
    cidrs_v6="$(_extract_cidrs_v6 "${raw_v6}")"
    if [ -n "${cidrs_v4}" ] && [ -n "${cidrs_v6}" ]; then
      src="committed bundle (${bundle_v4})"
    fi
  fi

  if [ -z "${src}" ]; then
    printf '# Real-IP trust ranges unavailable; per-IP controls disabled by posture guard.\n' > "${CF_REALIP_CONF}"
    chmod 644 "${CF_REALIP_CONF}" || true
    warn "no valid live, cached, or bundled CDN ranges; real-IP restoration INERT"
    return 0
  fi

  tmp=$(mktemp)
  {
    echo "# Generated by deploy.sh (${SITE_NAME}) from ${src}. Do not edit."
    printf '%s\n%s\n' "${cidrs_v4}" "${cidrs_v6}" | sed 's/^/set_real_ip_from /; s/$/;/'
    echo "real_ip_header ${REALIP_HEADER};"
    echo "real_ip_recursive on;"
  } > "${tmp}"
  chmod 644 "${tmp}"
  if ! cmp -s "${tmp}" "${CF_REALIP_CONF}" 2>/dev/null; then
    mv "${tmp}" "${CF_REALIP_CONF}"
    log "real-IP trust list updated from ${src}"
  else
    rm -f "${tmp}"
  fi
}

# Resolve DOMAIN's globally routable public IP(s), ignoring /etc/hosts loopback
# or private entries so a host whose FQDN hostname == DOMAIN is never misread
# as "direct" (which would drop Cloudflare real-IP restoration).
_resolve_public_domain_ips() {
  local raw="" pub="" host="${DOMAIN:-localhost}"
  raw="$(getent ahosts "${host}" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ' || true)"
  # shellcheck disable=SC2086
  pub="$(_filter_public_ips ${raw})"
  if [ -z "${pub}" ] && command -v dig >/dev/null 2>&1; then
    raw="$(dig +short +time=3 +tries=1 A "${host}" 2>/dev/null; dig +short +time=3 +tries=1 AAAA "${host}" 2>/dev/null)"
    # shellcheck disable=SC2086
    pub="$(_filter_public_ips ${raw})"
  fi
  echo "${pub}"
}

# Tri-state CDN posture: behind | direct | unknown.
# BEHIND_CF is "yes" ONLY on confirmed "behind" so AOP mTLS fails open.
detect_cdn_posture() {
  CDN_POSTURE="unknown"; BEHIND_CF="no"
  local dom="${DOMAIN:-localhost}"
  [ -n "$(_cf_cidrs)" ] || { log "[cdn] no trusted real-IP ranges; posture unknown"; return 0; }
  command -v python3 >/dev/null 2>&1 || { log "[cdn] python3 unavailable; posture unknown"; return 0; }
  local pub_ips first_ip
  pub_ips="$(_resolve_public_domain_ips)"
  first_ip="${pub_ips%% *}"
  if [ -z "${first_ip}" ]; then
    log "[cdn] could not resolve a public IP for ${dom}; posture unknown"
    return 0
  fi
  if python3 - "${CF_REALIP_CONF}" ${pub_ips} <<'PY'
import sys, re, ipaddress
nets = []
with open(sys.argv[1], encoding="utf-8") as fh:
    for line in fh:
        m = re.search(r"set_real_ip_from\s+(\S+);", line)
        if m:
            try:
                nets.append(ipaddress.ip_network(m.group(1)))
            except ValueError:
                pass
ips = [ipaddress.ip_address(a) for a in sys.argv[2:]]
sys.exit(0 if ips and any(any(ip in n for n in nets) for ip in ips) else 1)
PY
  then
    CDN_POSTURE="behind"; BEHIND_CF="yes"
    log "[cdn] ${dom} -> ${first_ip} is a trusted CDN edge; real-IP header trusted"
  else
    CDN_POSTURE="direct"
    log "[cdn] ${dom} -> ${first_ip} is NOT a trusted CDN edge; serving direct (real-IP header NOT trusted)"
  fi
}

compute_realip_trust() {
  if [ "${CDN_POSTURE:-unknown}" = "direct" ] || [ -n "$(_cf_cidrs)" ]; then
    REALIP_TRUSTED=1
  else
    REALIP_TRUSTED=0
    warn "behind CDN with no real-IP trust ranges; per-IP rate limiting, L7 denylist, and HTTP fail2ban jails disabled"
  fi
  export REALIP_TRUSTED CDN_POSTURE BEHIND_CF
}

_realip_trusted() {
  if [ -n "${REALIP_TRUSTED:-}" ]; then
    echo "${REALIP_TRUSTED}"
  elif [ -n "$(_cf_cidrs)" ]; then
    echo 1
  else
    echo 0
  fi
}

install_cf_origin_pull_ca() {
  local tmp; tmp=$(mktemp)
  if curl -fsSL --max-time 10 --retry 2 --retry-delay 2 "${CF_AOP_CA_URL}" -o "${tmp}" 2>/dev/null \
     && [ -s "${tmp}" ] && grep -q "BEGIN CERTIFICATE" "${tmp}"; then
    chmod 644 "${tmp}"
    mv "${tmp}" "${AOP_CA_CONF}"
    log "[aop] installed Cloudflare origin-pull CA (${AOP_CA_CONF})"
  else
    rm -f "${tmp}"
    if [ -f "${AOP_CA_CONF}" ]; then
      warn "[aop] CA fetch failed; keeping existing ${AOP_CA_CONF}"
    else
      warn "[aop] CA fetch failed and no cached CA; origin mTLS will not be enforced"
    fi
  fi
}

ensure_cdn_posture_and_aop() {
  update_cloudflare_realip
  detect_cdn_posture
  compute_realip_trust
  if is_truthy "${CF_AUTHENTICATED_ORIGIN_PULL}"; then
    install_cf_origin_pull_ca
    [ "${CDN_POSTURE}" = "behind" ] || warn "[aop] enabled but posture=${CDN_POSTURE}; mTLS will NOT be enforced (fail-open)"
  fi
}

# --- host hardening (ufw, sysctl, journald, logrotate, fail2ban) -------------
_other_nginx_files() {
  local f base own_base static_base
  own_base="$(basename "${NGINX_SITE_ENABLED}")"
  static_base="$(basename "${NGINX_STATIC_SITE_ENABLED}")"
  if [ -d "${NGINX_SITES_DIR}" ]; then
    for f in "${NGINX_SITES_DIR}"/*; do
      [ -f "$f" ] || continue
      base="$(basename "$f")"
      [ "$base" = "$own_base" ] && continue
      [ "$base" = "$static_base" ] && continue
      [ "$base" = "default" ] && continue
      printf '%s\n' "$f"
    done
  fi
  if [ -d "${NGINX_CONFD_DIR}" ]; then
    for f in "${NGINX_CONFD_DIR}"/*.conf; do
      [ -f "$f" ] || continue
      base="$(basename "$f")"
      [ "$base" = "$own_base" ] && continue
      [ "$base" = "$static_base" ] && continue
      printf '%s\n' "$f"
    done
  fi
  if [ -f "${NGINX_CONF}" ]; then
    printf '%s\n' "${NGINX_CONF}"
  fi
}

_other_site_owns_default_server() {
  local f
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if grep -qE '^[^#]*(^|[[:space:]{;])listen[[:space:]][^#]*default_server' "$f" 2>/dev/null; then
      return 0
    fi
  done <<< "$(_other_nginx_files)"
  return 1
}

_other_site_defines_http_realip() {
  local f
  while IFS= read -r f; do
    [ -n "$f" ] || continue
    if grep -qE '^[^#]*(^|[[:space:]{;])include[[:space:]]+/etc/nginx/.*realip\.conf;' "$f" 2>/dev/null \
       || grep -qE '^[^#]*(^|[[:space:]{;])real_ip_header[[:space:]]' "$f" 2>/dev/null; then
      return 0
    fi
  done <<< "$(_other_nginx_files)"
  return 1
}

should_enable_catchall() {
  case "${ENABLE_CATCHALL}" in
    1|true|yes) return 0 ;;
    0|false|no) return 1 ;;
    auto)
      if _other_site_owns_default_server; then return 1; else return 0; fi
      ;;
    *) return 1 ;;
  esac
}

_http_jails() {
  if should_enable_catchall; then
    echo "${SITE_NAME}-nginx-probe ${SITE_NAME}-nginx-catchall"
  else
    echo "${SITE_NAME}-nginx-probe"
  fi
}

_http_jail_log() {
  case "$1" in
    "${SITE_NAME}-nginx-probe")    echo "/var/log/nginx/${SITE_NAME}-probes.log" ;;
    "${SITE_NAME}-nginx-catchall") echo "/var/log/nginx/${SITE_NAME}-catchall.log" ;;
  esac
}

_http_jail_sample_line() {
  local ts; ts=$(LC_ALL=C date '+%d/%b/%Y:%H:%M:%S %z')
  case "$1" in
    "${SITE_NAME}-nginx-probe")    echo "203.0.113.7 - - [${ts}] \"GET /.env HTTP/1.1\" 444 0 \"-\" \"selftest\"" ;;
    "${SITE_NAME}-nginx-catchall") echo "203.0.113.7 [${ts}] cpanel.example.com \"GET /.env HTTP/1.1\"" ;;
  esac
}

_write_http_jail() {
  cat > "/etc/fail2ban/jail.d/$1.local" <<EOF
[$1]
enabled = true
backend = auto
filter = ${HTTP_JAIL_FILTER}
logpath = $(_http_jail_log "$1")
maxretry = $2
findtime = $3
bantime = $4
$5
ignoreip = $6
action = ${SITE_NAME}-nginx-deny
EOF
}

_other_f2b_section_exists() { # _other_f2b_section_exists <section> <own-file>
  local section="$1" own="$2" f
  for f in /etc/fail2ban/jail.d/*.local; do
    [ -f "$f" ] || continue
    [ "$f" = "$own" ] && continue
    grep -qE "^\[${section}\][[:space:]]*$" "$f" 2>/dev/null && return 0
  done
  return 1
}

install_denylist_reload_timer() {
  command -v systemctl >/dev/null 2>&1 || return 0
  cat > "/usr/local/sbin/${SITE_NAME}-nginx-denylist-reload.sh" <<EOF
#!/bin/bash
set -u
deny="${DENYLIST_CONF}"
stamp="/run/${SITE_NAME}-nginx-denylist.sha256"
[ -f "\${deny}" ] || exit 0
reload_under_lock() {
  local cur prev
  cur="\$(sha256sum "\${deny}" 2>/dev/null | cut -d' ' -f1)"
  prev="\$(cat "\${stamp}" 2>/dev/null || true)"
  [ "\${cur}" = "\${prev}" ] && return 0
  if /usr/sbin/nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1; then
    printf '%s\n' "\${cur}" > "\${stamp}"
  fi
}
if command -v flock >/dev/null 2>&1; then
  (
    flock -w 15 8 || exit 0
    reload_under_lock
  ) 8>>"\${deny}.lock"
else
  reload_under_lock
fi
EOF
  chmod 755 "/usr/local/sbin/${SITE_NAME}-nginx-denylist-reload.sh"
  cat > "/etc/systemd/system/${SITE_NAME}-nginx-denylist-reload.service" <<EOF
[Unit]
Description=Reload nginx when ${SITE_NAME} fail2ban L7 denylist changes
After=nginx.service
[Service]
Type=oneshot
ExecStart=/usr/local/sbin/${SITE_NAME}-nginx-denylist-reload.sh
EOF
  cat > "/etc/systemd/system/${SITE_NAME}-nginx-denylist-reload.timer" <<EOF
[Unit]
Description=Debounced nginx reload for ${SITE_NAME} L7 denylist changes
[Timer]
OnBootSec=30s
OnUnitActiveSec=10s
AccuracySec=1s
[Install]
WantedBy=timers.target
EOF
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl enable --now "${SITE_NAME}-nginx-denylist-reload.timer" >/dev/null 2>&1 || true
}

_denylist_remove_ip() {
  local ip="$1" deny="$2" tmp rc=0
  tmp=$(mktemp "${deny}.XXXXXX")
  grep -vxF "${ip} 1;" "${deny}" > "${tmp}" || rc=$?
  if [ "$rc" -le 1 ]; then
    chmod 644 "${tmp}" 2>/dev/null || true
    mv -f "${tmp}" "${deny}"
  else
    rm -f "${tmp}"
  fi
}

scrub_denylist() {
  local removed=0 ip jail
  [ -f "${DENYLIST_CONF}" ] || return 0
  for ip in "$@"; do
    [ -n "${ip}" ] || continue
    if grep -qxF "${ip} 1;" "${DENYLIST_CONF}" 2>/dev/null; then
      if command -v flock >/dev/null 2>&1; then
        (flock -w 15 8 && _denylist_remove_ip "${ip}" "${DENYLIST_CONF}") 8>>"${DENYLIST_CONF}.lock" 2>/dev/null || true
      else
        _denylist_remove_ip "${ip}" "${DENYLIST_CONF}" 2>/dev/null || true
      fi
      if command -v fail2ban-client >/dev/null 2>&1; then
        for jail in $(_http_jails); do
          fail2ban-client set "${jail}" unbanip "${ip}" >/dev/null 2>&1 || true
        done
      fi
      removed=1
    fi
  done
  [ "${removed}" = "1" ] && systemctl reload nginx 2>/dev/null || true
  return 0
}

verify_http_jails() {
  command -v fail2ban-client >/dev/null 2>&1 || return 0
  local jails jail i status pending logfile lp_out rx_out broken=""
  jails="$(_http_jails)"
  for i in $(seq 1 15); do
    status=$(fail2ban-client status 2>/dev/null || true)
    pending=""
    for jail in ${jails}; do
      case "${status}" in *"${jail}"*) ;; *) pending=1 ;; esac
    done
    [ -z "${pending}" ] && break
    sleep 1
  done
  for jail in ${jails}; do
    logfile=$(_http_jail_log "${jail}")
    lp_out=$(fail2ban-client get "${jail}" logpath 2>/dev/null || true)
    rx_out=$(fail2ban-regex "$(_http_jail_sample_line "${jail}")" "/etc/fail2ban/filter.d/${HTTP_JAIL_FILTER}.conf" 2>/dev/null || true)
    if ! printf '%s\n' "${lp_out}" | grep -F "${logfile}" >/dev/null; then
      broken="${broken} ${jail}(not-tailing-${logfile})"
    elif ! printf '%s\n' "${rx_out}" | grep -F ' 1 matched' >/dev/null; then
      broken="${broken} ${jail}(filter-mismatch)"
    fi
  done
  if [ -n "${broken}" ]; then
    warn "fail2ban HTTP jails that cannot ban:${broken}"
  else
    log "fail2ban HTTP jails verified live: ${jails}"
  fi
}

configure_http_fail2ban_jails() {
  command -v fail2ban-client >/dev/null 2>&1 || return 0
  if [ "${REALIP_TRUSTED:-0}" != "1" ]; then
    rm -f "/etc/fail2ban/jail.d/${SITE_NAME}-nginx-probe.local" \
          "/etc/fail2ban/jail.d/${SITE_NAME}-nginx-catchall.local" 2>/dev/null || true
    systemctl enable fail2ban >/dev/null 2>&1 || true
    systemctl restart fail2ban 2>/dev/null || true
    warn "HTTP fail2ban jails disabled (real-IP untrusted); sshd jail active"
    return 0
  fi

  cat > "/etc/fail2ban/filter.d/${HTTP_JAIL_FILTER}.conf" <<'EOF'
[Definition]
failregex = ^<HOST>
ignoreregex =
EOF
  cat > "/etc/fail2ban/action.d/${SITE_NAME}-nginx-deny.conf" <<EOF
[Definition]
actionban = flock ${DENYLIST_CONF}.lock sh -c 'grep -qxF "<ip> 1;" ${DENYLIST_CONF} || echo "<ip> 1;" >> ${DENYLIST_CONF}'
actionunban = flock ${DENYLIST_CONF}.lock sh -c 'tmp=\$(mktemp ${DENYLIST_CONF}.XXXXXX) && if grep -vxF "<ip> 1;" ${DENYLIST_CONF} > "\$tmp" || [ \$? -eq 1 ]; then chmod 644 "\$tmp" && mv -f "\$tmp" ${DENYLIST_CONF}; else rm -f "\$tmp"; exit 1; fi'
EOF
  install_denylist_reload_timer

  local self_ips ignore dedup ladder
  self_ips=$(derive_self_public_ips)
  ignore="127.0.0.1/8 ::1 10.0.0.0/8 172.16.0.0/12 192.168.0.0/16 $(_cf_cidrs) ${self_ips}"
  # shellcheck disable=SC2086
  dedup=$(printf '%s\n' ${ignore} | awk 'NF && !seen[$0]++' | tr '\n' ' ')
  ladder=$'bantime.factor = 1\nbantime.multipliers = 1 7 30 90 365'
  _write_http_jail "${SITE_NAME}-nginx-probe" 2 120 86400 "${ladder}" "${dedup}"
  if should_enable_catchall; then
    _write_http_jail "${SITE_NAME}-nginx-catchall" 20 600 86400 "${ladder}" "${dedup}"
  else
    rm -f "/etc/fail2ban/jail.d/${SITE_NAME}-nginx-catchall.local" 2>/dev/null || true
  fi
  systemctl enable fail2ban >/dev/null 2>&1 || true
  systemctl restart fail2ban 2>/dev/null || warn "fail2ban restart reported an issue"
  # shellcheck disable=SC2086
  scrub_denylist ${self_ips}
  verify_http_jails
  log "host hardening applied (self IPs: ${self_ips:-none})"
}

_ssh_ports() {
  local ports=""
  if command -v sshd >/dev/null 2>&1; then
    ports="$(sshd -T 2>/dev/null | awk '/^port /{print $2}' | tr '\n' ' ' || true)"
  fi
  if [ -n "${SSH_CONNECTION:-}" ]; then
    ports="${ports} $(printf '%s' "${SSH_CONNECTION}" | awk '{print $4}')"
  fi
  ports="$(printf '%s\n' ${ports} | awk '/^[0-9]+$/ && !seen[$0]++' | tr '\n' ' ' || true)"
  echo "${ports:-22}"
}

ensure_firewall() {
  [ "$SKIP_HARDEN" = "1" ] && return 0
  [ "$SKIP_FIREWALL" = "1" ] && return 0
  command -v ufw >/dev/null 2>&1 || { log "ufw not installed; skipping firewall"; return 0; }
  local ssh_ports p
  ssh_ports="$(_ssh_ports)"
  log "configuring ufw firewall (limit SSH port(s): ${ssh_ports}, allow 80/443)"
  for p in ${ssh_ports}; do
    ufw limit "${p}/tcp" >/dev/null 2>&1 || ufw limit "${p}/tcp"
  done
  ufw allow 80/tcp >/dev/null 2>&1 || ufw allow 80/tcp
  ufw allow 443/tcp >/dev/null 2>&1 || ufw allow 443/tcp
  ufw --force enable >/dev/null 2>&1 || true
}

harden_host() {
  [ "$SKIP_HARDEN" = "1" ] && { warn "SKIP_HARDEN=1 -- skipping host hardening"; return 0; }

  # Unattended security upgrades
  if command -v apt-get >/dev/null 2>&1; then
    if ! dpkg -s unattended-upgrades >/dev/null 2>&1; then
      DEBIAN_FRONTEND=noninteractive apt-get install -y unattended-upgrades >/dev/null 2>&1 || true
    fi
    cat > "/etc/apt/apt.conf.d/20${SITE_NAME}-auto-upgrades" <<'EOF'
APT::Periodic::Update-Package-Lists "1";
APT::Periodic::Unattended-Upgrade "1";
EOF
  fi

  # Kernel network & memory tuning (rp_filter=2 loose mode stays safe with Docker/multi-NIC)
  cat > "/etc/sysctl.d/99-${SITE_NAME}.conf" <<'EOF'
vm.swappiness = 10
vm.vfs_cache_pressure = 50
net.ipv4.tcp_syncookies = 1
net.ipv4.conf.all.rp_filter = 2
net.ipv4.conf.default.rp_filter = 2
net.ipv4.icmp_echo_ignore_broadcasts = 1
net.ipv4.icmp_ignore_bogus_error_responses = 1
net.ipv4.conf.all.accept_source_route = 0
net.ipv4.conf.all.accept_redirects = 0
net.ipv4.conf.all.send_redirects = 0
net.ipv6.conf.all.accept_source_route = 0
net.ipv6.conf.all.accept_redirects = 0
net.ipv4.conf.all.log_martians = 1
EOF
  sysctl --system >/dev/null 2>&1 || warn "sysctl reload reported an issue; continuing"

  # Cap journald archive size and rotate deploy.log
  mkdir -p /etc/systemd/journald.conf.d
  cat > "/etc/systemd/journald.conf.d/50-${SITE_NAME}.conf" <<'EOF'
[Journal]
SystemMaxUse=200M
SystemMaxFileSize=50M
MaxRetentionSec=1month
EOF
  systemctl restart systemd-journald 2>/dev/null || true

  if [ -d /etc/logrotate.d ]; then
    cat > "/etc/logrotate.d/${SITE_NAME}-deploy" <<EOF
${DEPLOY_LOG} {
    weekly
    rotate 8
    compress
    delaycompress
    missingok
    notifempty
    copytruncate
}
EOF
  fi

  # Ensure local hostname resolves cleanly
  local host_name
  host_name="$(hostname 2>/dev/null || true)"
  if [ -n "${host_name}" ] && ! getent hosts "${host_name}" >/dev/null 2>&1; then
    echo "127.0.1.1 ${host_name}" >> /etc/hosts
  fi

  # fail2ban defaults + sshd (co-host safe: do not duplicate another stack's sections)
  if command -v fail2ban-client >/dev/null 2>&1; then
    local f_def="/etc/fail2ban/jail.d/${SITE_NAME}-defaults.local"
    local f_ssh="/etc/fail2ban/jail.d/${SITE_NAME}-sshd.local"
    if ! _other_f2b_section_exists "DEFAULT" "$f_def"; then
      cat > "$f_def" <<'EOF'
[DEFAULT]
bantime.increment = true
bantime.factor = 2
bantime.maxtime = 52w
bantime.rndtime = 600
bantime.overalljails = true
EOF
      if [ ! -f /etc/fail2ban/fail2ban.local ]; then
        cat > /etc/fail2ban/fail2ban.local <<'EOF'
[Definition]
logtarget = /var/log/fail2ban.log
dbpurgeage = 60w
EOF
        touch /var/log/fail2ban.log 2>/dev/null || true
      fi
    fi
    if ! _other_f2b_section_exists "sshd" "$f_ssh"; then
      cat > "$f_ssh" <<'EOF'
[sshd]
enabled = true
maxretry = 4
findtime = 600
bantime = 86400
EOF
    fi
  fi

  if [ "$SKIP_EDGE" = "1" ] || is_local_domain "${DOMAIN:-localhost}"; then
    command -v fail2ban-client >/dev/null 2>&1 && { systemctl enable fail2ban >/dev/null 2>&1 || true; systemctl restart fail2ban 2>/dev/null || true; }
    return 0
  fi

  ensure_cdn_posture_and_aop

  mkdir -p "$(dirname "${DENYLIST_CONF}")" /var/log/nginx
  [ -f "${DENYLIST_CONF}" ] || { echo "# fail2ban-managed nginx denylist: <ip> 1;" > "${DENYLIST_CONF}"; chmod 644 "${DENYLIST_CONF}" || true; }

  local jail jail_log
  for jail in "${SITE_NAME}-nginx-probe" "${SITE_NAME}-nginx-catchall"; do
    jail_log=$(_http_jail_log "${jail}")
    [ -f "${jail_log}" ] || touch "${jail_log}"
    id www-data >/dev/null 2>&1 && chown www-data:adm "${jail_log}" 2>/dev/null || true
  done

  configure_http_fail2ban_jails
}

# --- nginx rendering (TLS modes, scanner sink, posture-safe controls) --------
public_host_list() {
  local hosts="${DOMAIN}"
  if [ -n "${WWW_DOMAIN:-}" ] && [ "${WWW_DOMAIN}" != "${DOMAIN}" ]; then
    hosts="${hosts} ${WWW_DOMAIN}"
  fi
  echo "${hosts}"
}

_effective_tls_mode() {
  case "${TLS_MODE}" in
    origin) echo "origin" ;;
    letsencrypt) echo "letsencrypt" ;;
    auto)
      if [ -f "${TLS_CERT_PATH}" ] && [ -f "${TLS_KEY_PATH}" ]; then
        echo "origin"
      else
        echo "letsencrypt"
      fi
      ;;
    *) die "invalid TLS_MODE '${TLS_MODE}' (use auto|letsencrypt|origin)" ;;
  esac
}

cert_live_dir() { echo "/etc/letsencrypt/live/${DOMAIN}"; }

active_cert_path() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    echo "${TLS_CERT_PATH}"
  else
    echo "$(cert_live_dir)/fullchain.pem"
  fi
}

active_key_path() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    echo "${TLS_KEY_PATH}"
  else
    echo "$(cert_live_dir)/privkey.pem"
  fi
}

cert_exists() {
  [ -f "$(active_cert_path)" ] && [ -f "$(active_key_path)" ]
}

cert_fresh() {
  cert_exists && openssl x509 -checkend 2592000 -noout -in "$(active_cert_path)" >/dev/null 2>&1
}

cert_sans_complete() {
  [ "$(_effective_tls_mode)" = "origin" ] && return 0
  local cert host sans
  cert="$(active_cert_path)"
  [ -f "$cert" ] || return 1
  sans="$(openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null | tr -d ' ' | tr ',' '\n' || true)"
  for host in $(public_host_list); do
    if ! printf '%s\n' "$sans" | grep -Fx "DNS:${host}" >/dev/null; then
      log "existing certificate is missing SAN: ${host}"
      return 1
    fi
  done
  return 0
}

_has_ipv6() { [ -f /proc/net/if_inet6 ]; }

render_brotli_block() {
  compgen -G "/etc/nginx/modules-enabled/*brotli*.conf" >/dev/null 2>&1 || return 0
  cat <<'EOF'
    brotli on;
    brotli_comp_level 6;
    brotli_min_length 1024;
    brotli_types text/plain text/css text/javascript application/json application/javascript image/svg+xml;
EOF
}

render_tls_policy() {
  cat <<'EOF'
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_prefer_server_ciphers on;
    ssl_ciphers ECDHE-ECDSA-AES128-GCM-SHA256:ECDHE-RSA-AES128-GCM-SHA256:ECDHE-ECDSA-AES256-GCM-SHA384:ECDHE-RSA-AES256-GCM-SHA384;
EOF
}

render_origin_mtls() {
  is_truthy "${CF_AUTHENTICATED_ORIGIN_PULL:-false}" || return 0
  [ "${BEHIND_CF:-no}" = "yes" ] || return 0
  [ -f "${AOP_CA_CONF}" ] || return 0
  echo "    ssl_client_certificate ${AOP_CA_CONF};"
  echo "    ssl_verify_client on;"
}

render_realip_http_include() {
  [ -f "${CF_REALIP_CONF}" ] || return 0
  [ "${CDN_POSTURE:-unknown}" = "direct" ] && return 0
  _other_site_defines_http_realip && return 0
  echo "include ${CF_REALIP_CONF};"
}

render_realip_server_include() {
  [ -f "${CF_REALIP_CONF}" ] || return 0
  [ "${CDN_POSTURE:-unknown}" = "direct" ] && return 0
  _other_site_defines_http_realip || return 0
  echo "    include ${CF_REALIP_CONF};"
}

render_geo_block() {
  mkdir -p "$(dirname "${DENYLIST_CONF}")" 2>/dev/null || true
  [ -f "${DENYLIST_CONF}" ] || { echo "# fail2ban-managed nginx denylist: <ip> 1;" > "${DENYLIST_CONF}"; chmod 644 "${DENYLIST_CONF}" || true; }
  if [ "$(_realip_trusted)" = "1" ]; then
    cat <<EOF
geo \$${SITE_NAME}_blocked {
    default 0;
    include ${DENYLIST_CONF};
}
EOF
  else
    cat <<EOF
geo \$${SITE_NAME}_blocked {
    default 0;
}
EOF
  fi
}

render_limit_zones() {
  local key_value='$binary_remote_addr' trusted
  trusted=$(_realip_trusted)
  [ "${trusted}" = "1" ] || key_value='""'
  cat <<EOF
limit_req_zone ${key_value} zone=${SITE_NAME}_edge:10m rate=${NGINX_REQ_RATE}r/s;
limit_req_status 429;
limit_conn_zone ${key_value} zone=${SITE_NAME}_conn:10m;
limit_conn_status 429;
EOF
  if [ "${trusted}" = "1" ] && should_enable_catchall; then
    echo "log_format ${SITE_NAME}_catchall '\$remote_addr [\$time_local] \$host \"\$request\"';"
  fi
}

render_upstream_block() {
  cat <<EOF
upstream ${SITE_NAME}_app {
    server 127.0.0.1:${PORT:-8080};
    keepalive ${NGINX_UPSTREAM_KEEPALIVE};
}
EOF
}

render_probe_block() {
  local probe_log="/var/log/nginx/${SITE_NAME}-probes.log"
  cat <<EOF
    if (\$${SITE_NAME}_blocked) { return 444; }
    limit_req zone=${SITE_NAME}_edge burst=${NGINX_REQ_BURST} nodelay;
    limit_conn ${SITE_NAME}_conn ${NGINX_CONN_LIMIT};

    # Sensitive dotfiles, VCS metadata, and credential directories (not /.well-known).
    location ~* (^|/)\.(env|git(hub|config|[-_]credentials)?|svn|hg|bzr|aws|ssh|kube|docker|config|azure|gcloud|gcp|openai|anthropic|claude|cursor|mcp|vercel|vscode|idea|composer|pip|pypirc|npmrc|yarnrc|netrc|htpasswd|htaccess|boto|s3cfg|profile|bashrc|bash_history|ds_store)([./~]|/|\$) {
        access_log ${probe_log};
        return 444;
    }

    # Interpreter, backup, dump, and IaC/key/config extensions.
    location ~* \.(php[0-9]?|phps|phtml|pht|asp|aspx|jsp|cgi|pl|py[co]?|axd|bak|old|swp|save|orig|sql|sqlite|sqlite3|dump|log|tfstate|tfvars|properties|ini|toml|ya?ml|env|pem|key|p12|pfx|war|conf)([?/.~]|\$) {
        access_log ${probe_log};
        return 444;
    }

    # Known secret/config filenames with structured extensions.
    location ~* (^|/)(wp-config|configuration|phpinfo|php-info|xmlrpc|composer|package-lock|pnpm-lock|yarn|docker-compose|requirements|serviceaccountkey|service[-_]account|gcp[-_]key|google[-_]credentials|sa[-_]key|keyfile|stripe[-_]keys|vault|secrets|credentials|terraform|appsettings|firebase[a-z0-9_-]*|client[-_]secrets?)(\.[a-zA-Z0-9_-]+)*\.(php[0-9]?|json|lock|ya?ml|txt|bak|old|key|env|ini|properties|conf)(\$|[?/]) {
        access_log ${probe_log};
        return 444;
    }

    # Backup / DB dump archives.
    location ~* (^|/)(backup|backups|wwwroot|public_html|htdocs|dbdump|dump)(\.[a-zA-Z0-9_-]+)*\.(zip|tar|tar\.gz|tgz|tar\.bz2|tbz2|gz|bz2|7z|rar)(\$|[?/]) {
        access_log ${probe_log};
        return 444;
    }

    # Foreign-framework paths and exact non-app artifacts.
    location ~* ^/(config|public|debug|__debug__|_debugbar|_profiler|@fs|@vite|@id|__|wp-admin|wp-content|wp-includes|wp-json|vendor/phpunit|cgi-bin|actuator|solr|boaform|HNAP1|telescope|_ignition)/ {
        access_log ${probe_log};
        return 444;
    }
    location ~* ^/(id_(rsa|dsa|ecdsa|ed25519)(\.pub)?|private-key|server-info|server-status|nginx_status|metrics|web\.config|rclone\.conf|local\.settings\.json|containers/json|eval-stdin|wp-login\.php|__vite_[a-z_]+|@react-refresh)\$ {
        access_log ${probe_log};
        return 444;
    }
    location ~* ^/dockerfile(\$|[?/]) {
        access_log ${probe_log};
        return 444;
    }
EOF
}

render_proxy_locations() {
  cat <<EOF
    proxy_set_header X-Real-IP         \$remote_addr;
    proxy_set_header X-Forwarded-For   \$remote_addr;
    proxy_set_header X-Forwarded-Proto \$scheme;
    proxy_set_header Host              \$host;
    proxy_http_version 1.1;
    proxy_set_header Connection        "";

    location /mcp {
        proxy_pass http://${SITE_NAME}_app;
        proxy_read_timeout 300s;
        proxy_send_timeout 300s;
        proxy_buffering off;
    }
    location / {
        proxy_pass http://${SITE_NAME}_app;
        proxy_read_timeout 60s;
    }
EOF
}

render_catchall_http() {
  should_enable_catchall || return 0
  local catch_log=""
  [ "$(_realip_trusted)" = "1" ] && catch_log="    access_log /var/log/nginx/${SITE_NAME}-catchall.log ${SITE_NAME}_catchall;"
  cat <<EOF

server {
    listen 80 default_server;
$(_has_ipv6 && echo "    listen [::]:80 default_server;")
    server_name _;
$(render_realip_server_include)
${catch_log}
    location ^~ /.well-known/acme-challenge/ {
        access_log off;
        root ${WEBROOT};
    }
    location / { return 444; }
}
EOF
}

render_catchall_https() {
  should_enable_catchall || return 0
  local catch_log=""
  [ "$(_realip_trusted)" = "1" ] && catch_log="    access_log /var/log/nginx/${SITE_NAME}-catchall.log ${SITE_NAME}_catchall;"
  cat <<EOF

server {
    listen 443 ssl http2 default_server;
$(_has_ipv6 && echo "    listen [::]:443 ssl http2 default_server;")
    server_name _;
    ssl_certificate     $(active_cert_path);
    ssl_certificate_key $(active_key_path);
$(render_tls_policy)
$(render_realip_server_include)
${catch_log}
    return 444;
}
EOF
}

render_vhost() { # render_vhost <bootstrap|full>
  local mode="$1" brotli_block
  brotli_block="$(render_brotli_block)"

  cat <<EOF
# Managed by deploy.sh (${SITE_NAME}) -- do not edit by hand.
$(render_realip_http_include)
$(render_geo_block)
$(render_limit_zones)
$(render_upstream_block)
$(render_catchall_http)

server {
    listen 80;
$(_has_ipv6 && echo "    listen [::]:80;")
    server_name ${DOMAIN};
    server_tokens off;
$(render_realip_server_include)
    client_max_body_size 2m;
    location ^~ /.well-known/acme-challenge/ { root ${WEBROOT}; }
$(render_probe_block)
EOF
  if [ "$mode" = "full" ] && is_truthy "${REDIRECT_HTTP_TO_HTTPS}"; then
    cat <<'EOF'
    location / { return 301 https://$host$request_uri; }
}
EOF
  else
    # Serves ACME challenge AND proxies on :80 so Cloudflare works in any SSL mode
    # without redirect loops; set REDIRECT_HTTP_TO_HTTPS=true once Full (strict) is on.
    cat <<EOF
$(render_proxy_locations)
}
EOF
  fi

  if [ -n "${WWW_DOMAIN:-}" ] && [ "${WWW_DOMAIN}" != "${DOMAIN}" ]; then
    cat <<EOF

server {
    listen 80;
$(_has_ipv6 && echo "    listen [::]:80;")
    server_name ${WWW_DOMAIN};
    server_tokens off;
$(render_realip_server_include)
    location ^~ /.well-known/acme-challenge/ { root ${WEBROOT}; }
$(render_probe_block)
    location / { return 301 https://${DOMAIN}\$request_uri; }
}
EOF
  fi

  [ "$mode" = "bootstrap" ] && return 0

  render_catchall_https

  if [ -n "${WWW_DOMAIN:-}" ] && [ "${WWW_DOMAIN}" != "${DOMAIN}" ]; then
    cat <<EOF

server {
    listen 443 ssl http2;
$(_has_ipv6 && echo "    listen [::]:443 ssl http2;")
    server_name ${WWW_DOMAIN};
    server_tokens off;

    ssl_certificate     $(active_cert_path);
    ssl_certificate_key $(active_key_path);
$(render_tls_policy)
$(render_origin_mtls)
$(render_realip_server_include)
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
$(render_probe_block)
    location / { return 301 https://${DOMAIN}\$request_uri; }
}
EOF
  fi

  cat <<EOF

server {
    listen 443 ssl http2;
$(_has_ipv6 && echo "    listen [::]:443 ssl http2;")
    server_name ${DOMAIN};
    server_tokens off;

    ssl_certificate     $(active_cert_path);
    ssl_certificate_key $(active_key_path);
$(render_tls_policy)
$(render_origin_mtls)
$(render_realip_server_include)
    client_max_body_size 2m;
    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;

    gzip on;
    gzip_vary on;
    gzip_min_length 1024;
    gzip_types text/plain text/css text/javascript application/json application/javascript image/svg+xml;
${brotli_block}
$(render_probe_block)
$(render_proxy_locations)
}
EOF
}

tune_nginx_limits() {
  local conf="${NGINX_CONF}" backup
  local conns="${NGINX_WORKER_CONNECTIONS:-2048}" nofile="${NGINX_RLIMIT_NOFILE:-8192}"
  [ -f "${conf}" ] || return 0
  # Anchor to uncommented directives only; never lower an existing higher limit.
  local cur_conns cur_nofile
  cur_conns="$(awk '/^[[:space:]]*worker_connections[[:space:]]+[0-9]+;/{gsub(/[^0-9]/,"",$2); print $2; exit}' "${conf}" 2>/dev/null || echo 0)"
  cur_nofile="$(awk '/^[[:space:]]*worker_rlimit_nofile[[:space:]]+[0-9]+;/{gsub(/[^0-9]/,"",$2); print $2; exit}' "${conf}" 2>/dev/null || echo 0)"
  [ "${cur_conns:-0}" -ge "${conns}" ] && [ "${cur_nofile:-0}" -ge "${nofile}" ] && return 0

  backup=$(mktemp); cp -p "${conf}" "${backup}"
  if [ "${cur_conns:-0}" -lt "${conns}" ]; then
    sed -i -E "s/^([[:space:]]*)worker_connections[[:space:]]+[0-9]+;/\1worker_connections ${conns};/" "${conf}"
  fi
  if [ "${cur_nofile:-0}" -lt "${nofile}" ]; then
    if grep -qE "^[[:space:]]*worker_rlimit_nofile[[:space:]]+[0-9]+;" "${conf}"; then
      sed -i -E "s/^([[:space:]]*)worker_rlimit_nofile[[:space:]]+[0-9]+;/\1worker_rlimit_nofile ${nofile};/" "${conf}"
    else
      sed -i -E "0,/^events[[:space:]]*\{/s//worker_rlimit_nofile ${nofile};\n\nevents {/" "${conf}"
    fi
  fi
  if nginx -t >/dev/null 2>&1; then
    rm -f "${backup}"
    log "nginx tuned: worker_connections >= ${conns}, worker_rlimit_nofile >= ${nofile}"
  else
    cp -p "${backup}" "${conf}"; rm -f "${backup}"
    warn "nginx tuning rejected by nginx -t; nginx.conf left unchanged"
  fi
}

install_vhost() { # install_vhost <bootstrap|full>; reloads only if changed
  local tmp bak; tmp=$(mktemp); render_vhost "$1" > "$tmp"; chmod 644 "$tmp"
  if [ -f "$NGINX_SITE_AVAILABLE" ] && [ -L "$NGINX_SITE_ENABLED" ] && cmp -s "$tmp" "$NGINX_SITE_AVAILABLE"; then
    rm -f "$tmp"
    return 0
  fi
  mkdir -p "$(dirname "$NGINX_SITE_AVAILABLE")" "$(dirname "$NGINX_SITE_ENABLED")"
  bak=""; [ -f "$NGINX_SITE_AVAILABLE" ] && { bak=$(mktemp); cp -p "$NGINX_SITE_AVAILABLE" "$bak"; }
  mv "$tmp" "$NGINX_SITE_AVAILABLE"
  ln -sf "$NGINX_SITE_AVAILABLE" "$NGINX_SITE_ENABLED"
  if ! nginx -t; then
    warn "nginx config test failed; rolling back the vhost"
    if [ -n "$bak" ]; then mv "$bak" "$NGINX_SITE_AVAILABLE"; chmod 644 "$NGINX_SITE_AVAILABLE" || true
    else rm -f "$NGINX_SITE_AVAILABLE" "$NGINX_SITE_ENABLED"; fi
    die "nginx config test failed (rolled back to previous vhost)"
  fi
  [ -n "$bak" ] && rm -f "$bak"
  systemctl reload nginx 2>/dev/null || systemctl restart nginx
  log "nginx vhost (${1}) installed + reloaded"
}

obtain_cert() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    cert_exists || die "TLS_MODE=origin requires ${TLS_CERT_PATH} and ${TLS_KEY_PATH}"
    log "using Origin TLS certificate (${TLS_CERT_PATH})"
    return 0
  fi
  if cert_fresh && cert_sans_complete; then
    log "TLS certificate is valid and covers all hosts; skipping issuance"
    return 0
  fi
  local email="${LETSENCRYPT_EMAIL:-info@mayinsa.com}" hosts host domain_flags=()
  hosts="$(public_host_list)"
  for host in ${hosts}; do
    domain_flags+=(-d "${host}")
  done
  log "obtaining Let's Encrypt certificate for: ${hosts}"
  retry 2 10 -- certbot certonly --webroot -w "${WEBROOT}" --non-interactive --agree-tos \
    --email "${email}" --cert-name "${DOMAIN}" --expand "${domain_flags[@]}" \
    --deploy-hook "systemctl reload nginx" \
    || { warn "certbot could not issue a cert yet (DNS/Cloudflare not ready?). Left HTTP-only; re-run ./deploy.sh later."; return 1; }
}

ensure_cert_cron() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    rm -f "${CRON_FILE}" 2>/dev/null || true
    return 0
  fi
  cat > "${CRON_FILE}" <<EOF
0 3 * * * root certbot renew --quiet --deploy-hook "systemctl reload nginx"
EOF
  chmod 644 "${CRON_FILE}"
}

provision_edge() {
  [ "$SKIP_EDGE" = "1" ] && { warn "SKIP_EDGE=1 -- not touching nginx/TLS"; return 0; }
  is_local_domain "${DOMAIN:-localhost}" && { log "local domain -- skipping nginx/TLS"; return 0; }

  local tls_mode; tls_mode="$(_effective_tls_mode)"
  if [ "${tls_mode}" = "origin" ] && ! cert_exists; then
    die "TLS_MODE=origin requires ${TLS_CERT_PATH} and ${TLS_KEY_PATH}"
  fi

  log "provisioning edge (nginx + TLS) for $(public_host_list) [mode=${tls_mode}]"
  systemctl enable --now nginx >/dev/null 2>&1 || true
  mkdir -p "${WEBROOT}"
  if should_enable_catchall; then
    rm -f "${NGINX_SITES_DIR}/default"
  fi
  tune_nginx_limits

  if [ -z "${REALIP_TRUSTED:-}" ]; then
    ensure_cdn_posture_and_aop
  fi

  if cert_exists; then
    install_vhost full
    if ! cert_fresh || ! cert_sans_complete; then
      log "expanding/renewing TLS certificate while keeping HTTPS online"
      obtain_cert || true
      install_vhost full
    fi
  else
    install_vhost bootstrap
    if obtain_cert; then
      install_vhost full
    fi
  fi

  if cert_exists; then
    retire_former_edge
    ensure_cert_cron
  fi
}

# --- optional split-host static marketing site (STATIC_SITE_DOMAIN) ----------
static_site_hosts() {
  local out="${STATIC_SITE_DOMAIN}"
  if [ -n "${STATIC_SITE_WWW:-}" ] && [ "${STATIC_SITE_WWW}" != "${STATIC_SITE_DOMAIN}" ]; then
    out="${out} ${STATIC_SITE_WWW}"
  fi
  echo "${out}"
}

static_cert_path() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    echo "${TLS_CERT_PATH}"
  else
    echo "/etc/letsencrypt/live/${STATIC_SITE_DOMAIN}/fullchain.pem"
  fi
}

static_key_path() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    echo "${TLS_KEY_PATH}"
  else
    echo "/etc/letsencrypt/live/${STATIC_SITE_DOMAIN}/privkey.pem"
  fi
}

static_cert_exists() {
  [ -f "$(static_cert_path)" ] && [ -f "$(static_key_path)" ]
}

static_cert_fresh() {
  local cert; cert="$(static_cert_path)"
  [ -f "$cert" ] && openssl x509 -in "$cert" -noout -checkend 2592000 >/dev/null 2>&1
}

static_cert_sans_complete() {
  [ "$(_effective_tls_mode)" = "origin" ] && return 0
  local cert sans host
  cert="$(static_cert_path)"
  [ -f "$cert" ] || return 1
  sans="$(openssl x509 -in "$cert" -noout -ext subjectAltName 2>/dev/null | tr -d ' ' | tr ',' '\n' || true)"
  for host in $(static_site_hosts); do
    if ! printf '%s\n' "$sans" | grep -Fx "DNS:${host}" >/dev/null; then
      log "static-site certificate is missing SAN: ${host}"
      return 1
    fi
  done
  return 0
}

obtain_static_cert() {
  if [ "$(_effective_tls_mode)" = "origin" ]; then
    static_cert_exists || die "TLS_MODE=origin requires ${TLS_CERT_PATH} and ${TLS_KEY_PATH}"
    return 0
  fi
  if static_cert_fresh && static_cert_sans_complete; then
    log "static-site TLS certificate is valid and covers all hosts; skipping issuance"
    return 0
  fi
  local email="${LETSENCRYPT_EMAIL:-info@mayinsa.com}" hosts host domain_flags=()
  hosts="$(static_site_hosts)"
  for host in ${hosts}; do
    domain_flags+=(-d "${host}")
  done
  log "obtaining Let's Encrypt certificate for static site: ${hosts}"
  retry 2 10 -- certbot certonly --webroot -w "${WEBROOT}" --non-interactive --agree-tos \
    --email "${email}" --cert-name "${STATIC_SITE_DOMAIN}" --expand "${domain_flags[@]}" \
    --deploy-hook "systemctl reload nginx" \
    || { warn "certbot could not issue static-site cert yet; left HTTP-only"; return 1; }
}

sync_static_site() {
  [ -d "${STATIC_SITE_SRC}" ] || die "STATIC_SITE_SRC directory not found: ${STATIC_SITE_SRC}"
  local stage parent css_h js_h mark_h f
  parent="$(dirname "${STATIC_SITE_ROOT}")"
  mkdir -p "${parent}"
  stage="$(mktemp -d "${parent}/.${SITE_NAME}-site-stage.XXXXXX")"
  install -d -m 755 "${stage}" "${stage}/assets" "${stage}/assets/fonts"
  for f in index.html 404.html pricing.html terms.html privacy.html styles.css site.js robots.txt; do
    [ -f "${STATIC_SITE_SRC}/${f}" ] || { rm -rf "${stage}"; die "missing static site file: ${STATIC_SITE_SRC}/${f}"; }
    cp "${STATIC_SITE_SRC}/${f}" "${stage}/${f}"
  done
  cp -a "${STATIC_SITE_SRC}/assets/." "${stage}/assets/"

  css_h="$(sha256sum "${stage}/styles.css" | cut -c1-12)"
  js_h="$(sha256sum "${stage}/site.js" | cut -c1-12)"
  mark_h="$(sha256sum "${stage}/assets/mark.svg" | cut -c1-12)"
  for f in "${stage}/index.html" "${stage}/404.html" "${stage}/pricing.html" "${stage}/terms.html" "${stage}/privacy.html"; do
    sed -i \
      -e "s|href=\"/styles\\.css\"|href=\"/styles.css?v=${css_h}\"|g" \
      -e "s|src=\"/site\\.js\"|src=\"/site.js?v=${js_h}\"|g" \
      -e "s|href=\"/assets/mark\\.svg\"|href=\"/assets/mark.svg?v=${mark_h}\"|g" \
      -e "s|src=\"/assets/mark\\.svg\"|src=\"/assets/mark.svg?v=${mark_h}\"|g" \
      "${f}"
  done

  find "${stage}" -type d -exec chmod 755 {} +
  find "${stage}" -type f -exec chmod 644 {} +

  mkdir -p "${STATIC_SITE_ROOT}"
  chmod 755 "${STATIC_SITE_ROOT}"
  # Overwrite live files first, then prune obsolete files including nested assets (zero 404 window).
  cp -a "${stage}/." "${STATIC_SITE_ROOT}/"
  local rel
  while IFS= read -r -d '' f; do
    rel="${f#"${STATIC_SITE_ROOT}/"}"
    [ -e "${stage}/${rel}" ] || rm -f "$f"
  done < <(find "${STATIC_SITE_ROOT}" -type f -print0)
  find "${STATIC_SITE_ROOT}" -depth -mindepth 1 -type d -empty -delete 2>/dev/null || true
  rm -rf "${stage}"
  log "static site synced -> ${STATIC_SITE_ROOT} (css=${css_h} js=${js_h} mark=${mark_h})"
}

render_static_site_vhost() { # render_static_site_vhost <bootstrap|full>
  local mode="$1" brotli_block html_csp asset_csp
  brotli_block="$(render_brotli_block)"
  html_csp="default-src 'none'; img-src 'self'; font-src 'self'; style-src 'self'; script-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'; object-src 'none'"
  asset_csp="default-src 'none'; frame-ancestors 'none'"

  cat <<EOF
# Managed by deploy.sh (${SITE_NAME}-site) -- do not edit by hand.
# Coexists with ${SITE_NAME}.conf, which defines http-level real-IP, geo, and rate-limit zones.

server {
    listen 80;
$(_has_ipv6 && echo "    listen [::]:80;")
    server_name $(static_site_hosts);
    server_tokens off;
$(render_realip_server_include)
    location ^~ /.well-known/acme-challenge/ {
        root ${WEBROOT};
        default_type text/plain;
    }
$(render_probe_block)
EOF
  if [ "$mode" = "full" ] && is_truthy "${REDIRECT_HTTP_TO_HTTPS}"; then
    cat <<EOF
    location / { return 301 https://${STATIC_SITE_DOMAIN}\$request_uri; }
}
EOF
  else
    cat <<EOF
    root ${STATIC_SITE_ROOT};
    index index.html;
    error_page 404 /404.html;
    location / {
        try_files \$uri \$uri.html \$uri/ =404;
    }
}
EOF
  fi

  [ "$mode" = "bootstrap" ] && return 0

  if [ -n "${STATIC_SITE_WWW:-}" ] && [ "${STATIC_SITE_WWW}" != "${STATIC_SITE_DOMAIN}" ]; then
    cat <<EOF

server {
    listen 443 ssl http2;
$(_has_ipv6 && echo "    listen [::]:443 ssl http2;")
    server_name ${STATIC_SITE_WWW};
    server_tokens off;

    ssl_certificate     $(static_cert_path);
    ssl_certificate_key $(static_key_path);
$(render_tls_policy)
$(render_origin_mtls)
$(render_realip_server_include)

    add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
    add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;

    location ^~ /.well-known/acme-challenge/ {
        root ${WEBROOT};
        default_type text/plain;
    }
$(render_probe_block)
    location / { return 301 https://${STATIC_SITE_DOMAIN}\$request_uri; }
}
EOF
  fi

  cat <<EOF

server {
    listen 443 ssl http2;
$(_has_ipv6 && echo "    listen [::]:443 ssl http2;")
    server_name ${STATIC_SITE_DOMAIN};
    server_tokens off;

    ssl_certificate     $(static_cert_path);
    ssl_certificate_key $(static_key_path);
$(render_tls_policy)
$(render_origin_mtls)
$(render_realip_server_include)

    root ${STATIC_SITE_ROOT};
    index index.html;

    gzip on;
    gzip_vary on;
    gzip_min_length 1024;
    gzip_types text/plain text/css text/javascript application/javascript application/json image/svg+xml;
${brotli_block}
    error_page 404 /404.html;

    location ^~ /.well-known/acme-challenge/ {
        root ${WEBROOT};
        default_type text/plain;
    }
$(render_probe_block)

    location /assets/ {
        add_header Cache-Control "public, max-age=31536000, immutable" always;
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Referrer-Policy "strict-origin-when-cross-origin" always;
        add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
        add_header Content-Security-Policy "${asset_csp}" always;
        try_files \$uri =404;
    }

    location ~ ^/(styles\.css|site\.js)\$ {
        add_header Cache-Control "public, max-age=31536000, immutable" always;
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Referrer-Policy "strict-origin-when-cross-origin" always;
        add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
        add_header Content-Security-Policy "${asset_csp}" always;
        try_files \$uri =404;
    }

    location = /404.html {
        internal;
        add_header Cache-Control "no-store" always;
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Referrer-Policy "strict-origin-when-cross-origin" always;
        add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
        add_header Content-Security-Policy "${html_csp}" always;
    }

    location / {
        add_header Cache-Control "public, max-age=300, s-maxage=3600, stale-while-revalidate=86400" always;
        add_header Strict-Transport-Security "max-age=31536000; includeSubDomains; preload" always;
        add_header X-Content-Type-Options "nosniff" always;
        add_header X-Frame-Options "DENY" always;
        add_header Referrer-Policy "strict-origin-when-cross-origin" always;
        add_header Permissions-Policy "camera=(), microphone=(), geolocation=()" always;
        add_header Content-Security-Policy "${html_csp}" always;
        try_files \$uri \$uri.html \$uri/ =404;
    }
}
EOF
}

install_static_site_vhost() { # install_static_site_vhost <bootstrap|full>
  local tmp bak; tmp=$(mktemp); render_static_site_vhost "$1" > "$tmp"; chmod 644 "$tmp"
  if [ -f "$NGINX_STATIC_SITE_AVAILABLE" ] && [ -L "$NGINX_STATIC_SITE_ENABLED" ] && cmp -s "$tmp" "$NGINX_STATIC_SITE_AVAILABLE"; then
    rm -f "$tmp"
    return 0
  fi
  mkdir -p "$(dirname "$NGINX_STATIC_SITE_AVAILABLE")" "$(dirname "$NGINX_STATIC_SITE_ENABLED")"
  bak=""; [ -f "$NGINX_STATIC_SITE_AVAILABLE" ] && { bak=$(mktemp); cp -p "$NGINX_STATIC_SITE_AVAILABLE" "$bak"; }
  mv "$tmp" "$NGINX_STATIC_SITE_AVAILABLE"
  ln -sf "$NGINX_STATIC_SITE_AVAILABLE" "$NGINX_STATIC_SITE_ENABLED"
  if ! nginx -t; then
    warn "static-site nginx config test failed; rolling back"
    if [ -n "$bak" ]; then mv "$bak" "$NGINX_STATIC_SITE_AVAILABLE"; chmod 644 "$NGINX_STATIC_SITE_AVAILABLE" || true
    else rm -f "$NGINX_STATIC_SITE_AVAILABLE" "$NGINX_STATIC_SITE_ENABLED"; fi
    die "static-site nginx config test failed (rolled back)"
  fi
  [ -n "$bak" ] && rm -f "$bak"
  systemctl reload nginx 2>/dev/null || systemctl restart nginx
  log "static-site nginx vhost (${1}) installed + reloaded (${STATIC_SITE_DOMAIN})"
}

provision_static_site() {
  [ "$SKIP_EDGE" = "1" ] && return 0
  [ -n "${STATIC_SITE_DOMAIN:-}" ] || return 0
  is_local_domain "${STATIC_SITE_DOMAIN}" && return 0
  [ "${STATIC_SITE_DOMAIN}" = "${DOMAIN:-}" ] && { warn "STATIC_SITE_DOMAIN matches DOMAIN (${DOMAIN}); skipping split-host static site"; return 0; }

  sync_static_site
  mkdir -p "${WEBROOT}"
  if static_cert_exists; then
    install_static_site_vhost full
    if ! static_cert_fresh || ! static_cert_sans_complete; then
      obtain_static_cert || true
      install_static_site_vhost full
    fi
  else
    install_static_site_vhost bootstrap
    if obtain_static_cert; then
      install_static_site_vhost full
    fi
  fi
}

# --- database backup, autoheal, and build memory guard -----------------------
backup_bundled_db() { # backup_bundled_db <dc-cmd> [prefix] [strict|best-effort]
  local dc="$1" prefix="${2:-pre-migrate}" mode="${3:-best-effort}"
  command -v docker >/dev/null 2>&1 || { [ "$mode" = "strict" ] && die "docker unavailable for backup"; return 0; }
  if ! $dc ps db --format '{{.Health}}' 2>/dev/null | grep -qx 'healthy'; then
    if [ "$mode" = "strict" ]; then
      die "DB backup failed: bundled db service is not healthy"
    fi
    warn "DB backup skipped (bundled db service not running/healthy)"
    return 0
  fi
  mkdir -p "$BACKUP_DIR"
  chmod 700 "$BACKUP_DIR" 2>/dev/null || true
  local stamp out tmp errf db_user db_name
  stamp="$(date -u +%Y%m%d-%H%M%S)"
  out="${BACKUP_DIR}/${prefix}-${stamp}.sql"
  tmp="${out}.tmp"
  errf=$(mktemp)
  db_user="${DB_USER:-mayinsa}"
  db_name="${DB_NAME:-mayinsa}"
  if {
    printf '%s\n' "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN CREATE ROLE mayinsa_rls NOLOGIN NOBYPASSRLS; END IF; END \$\$;" \
      && $dc exec -T db pg_dump -U "${db_user}" "${db_name}"
  } > "${tmp}" 2>"${errf}" \
     && [ -s "${tmp}" ] && grep -q "PostgreSQL database dump complete" "${tmp}"; then
    rm -f "${errf}"
    mv "${tmp}" "${out}"
    chmod 600 "${out}" || true
    log "DB backup verified -> ${out} ($(wc -c < "${out}") bytes)"
    _offsite_push_backup "${out}"
    find "$BACKUP_DIR" -name "${prefix}-*.sql" -mtime +"$DB_BACKUP_RETENTION" -delete 2>/dev/null || true
  else
    local err_msg; err_msg="$(head -n 3 "${errf}" 2>/dev/null | tr '\n' ' ' || true)"
    rm -f "${tmp}" "${errf}" 2>/dev/null || true
    if [ "$mode" = "strict" ]; then
      die "DB backup failed (${err_msg:-incomplete dump})"
    fi
    warn "DB backup skipped or failed (${err_msg:-external DB or pg_dump unavailable})"
  fi
}

_offsite_push_backup() { # _offsite_push_backup <sql-path>
  local src="$1" gz
  [ -n "${BACKUP_S3_URI:-}${BACKUP_RSYNC_TARGET:-}" ] || return 0
  gz=$(mktemp "${src}.XXXXXX.gz")
  if ! gzip -c "${src}" > "${gz}" 2>/dev/null; then
    rm -f "${gz}" 2>/dev/null || true
    warn "offsite backup skipped (gzip compression failed)"
    return 0
  fi
  chmod 600 "${gz}" 2>/dev/null || true
  if [ -n "${BACKUP_S3_URI:-}" ]; then
    if command -v aws >/dev/null 2>&1; then
      if aws s3 cp --only-show-errors "${gz}" "${BACKUP_S3_URI%/}/$(basename "${src}").gz"; then
        log "offsite backup uploaded -> ${BACKUP_S3_URI%/}/$(basename "${src}").gz"
      else
        warn "offsite S3 upload failed (${BACKUP_S3_URI}); local dump kept at ${src}"
      fi
    else
      warn "BACKUP_S3_URI set but aws CLI is not installed"
    fi
  fi
  if [ -n "${BACKUP_RSYNC_TARGET:-}" ]; then
    if command -v rsync >/dev/null 2>&1; then
      if rsync -az "${gz}" "${BACKUP_RSYNC_TARGET%/}/$(basename "${src}").gz"; then
        log "offsite backup synced -> ${BACKUP_RSYNC_TARGET%/}/$(basename "${src}").gz"
      else
        warn "offsite rsync failed (${BACKUP_RSYNC_TARGET}); local dump kept at ${src}"
      fi
    else
      warn "BACKUP_RSYNC_TARGET set but rsync is not installed"
    fi
  fi
  rm -f "${gz}" 2>/dev/null || true
}

_cleanup_restore_scratch() {
  local dc="$1" db_user="$2" scratch="$3"
  $dc exec -T db psql -U "${db_user}" -d postgres -c "DROP DATABASE IF EXISTS ${scratch} WITH (FORCE);" >/dev/null 2>&1 || true
}

restore_test_bundled_db() { # restore_test_bundled_db <dc-cmd>
  local dc="$1" latest db_user scratch mem_cnt mig_cnt usr_cnt proj_cnt rc=0
  command -v docker >/dev/null 2>&1 || die "docker unavailable for restore-test"
  $dc ps db --format '{{.Health}}' 2>/dev/null | grep -qx 'healthy' \
    || die "bundled db service is not healthy"
  # Prefer scheduled daily dumps (taken after migrations settled) over pre-migrate dumps
  # taken before a fresh server's first migration pass.
  latest="$(ls -1t "${BACKUP_DIR}"/daily-*.sql 2>/dev/null | head -n 1 || true)"
  if [ -z "${latest}" ] || [ ! -s "${latest}" ]; then
    latest="$(ls -1t "${BACKUP_DIR}"/*.sql 2>/dev/null | head -n 1 || true)"
  fi
  [ -n "${latest}" ] && [ -s "${latest}" ] || die "no .sql backup files found in ${BACKUP_DIR}"
  db_user="${DB_USER:-mayinsa}"
  scratch="mayinsa_restore_test_$$"
  trap "_cleanup_restore_scratch \"${dc}\" \"${db_user}\" \"${scratch}\"" RETURN EXIT
  trap "_cleanup_restore_scratch \"${dc}\" \"${db_user}\" \"${scratch}\"; exit 130" INT
  trap "_cleanup_restore_scratch \"${dc}\" \"${db_user}\" \"${scratch}\"; exit 143" TERM
  log "restore-test: restoring $(basename "${latest}") into scratch DB ${scratch}"
  if ! $dc exec -T db psql -U "${db_user}" -d postgres -v ON_ERROR_STOP=1 \
       -c "DROP DATABASE IF EXISTS ${scratch} WITH (FORCE);" >/dev/null \
     || ! $dc exec -T db psql -U "${db_user}" -d postgres -v ON_ERROR_STOP=1 \
       -c "CREATE DATABASE ${scratch};" >/dev/null; then
    die "failed to create scratch DB ${scratch}"
  fi
  if ! $dc exec -T db psql -U "${db_user}" -d "${scratch}" -v ON_ERROR_STOP=1 < "${latest}" >/dev/null; then
    rc=1
  else
    mem_cnt="$($dc exec -T db psql -U "${db_user}" -d "${scratch}" -tAc "SELECT count(*) FROM fg_memories;" | tr -d '[:space:]' || true)"
    mig_cnt="$($dc exec -T db psql -U "${db_user}" -d "${scratch}" -tAc "SELECT count(*) FROM fg_migrations;" | tr -d '[:space:]' || true)"
    usr_cnt="$($dc exec -T db psql -U "${db_user}" -d "${scratch}" -tAc "SELECT count(*) FROM fg_users;" | tr -d '[:space:]' || true)"
    proj_cnt="$($dc exec -T db psql -U "${db_user}" -d "${scratch}" -tAc "SELECT count(*) FROM fg_projects;" | tr -d '[:space:]' || true)"
    case "${mem_cnt}:${mig_cnt}:${usr_cnt}:${proj_cnt}" in
      *[!0-9:]*|:*|*:|*::*) rc=1 ;;
      *)
        if [ -z "${mem_cnt}" ] || [ -z "${mig_cnt}" ] || [ -z "${usr_cnt}" ] || [ -z "${proj_cnt}" ] || [ "${mig_cnt}" -lt 1 ]; then
          rc=1
        else
          log "restore-test PASSED: memories=${mem_cnt}, migrations=${mig_cnt}, users=${usr_cnt}, projects=${proj_cnt} (from $(basename "${latest}"))"
        fi
        ;;
    esac
  fi
  $dc exec -T db psql -U "${db_user}" -d postgres -c "DROP DATABASE IF EXISTS ${scratch} WITH (FORCE);" >/dev/null 2>&1 || true
  trap - RETURN EXIT INT TERM
  [ "$rc" -eq 0 ] || die "restore-test failed for ${latest}"
}

install_backup_cron() {
  cat > "${BACKUP_CRON_FILE}" <<EOF
# Daily verified bundled Postgres backup (host local time). Managed by deploy.sh.
30 2 * * * root bash ${PROJECT_DIR}/deploy.sh --backup-db >/dev/null 2>&1 || logger -t ${SITE_NAME}-cron "daily db backup failed"
EOF
  chmod 644 "${BACKUP_CRON_FILE}" 2>/dev/null || true
}

install_autoheal_cron() {
  cat > "${AUTOHEAL_CRON_FILE}" <<EOF
# Restart containers Docker reports unhealthy. Managed by deploy.sh.
* * * * * root bash ${PROJECT_DIR}/deploy.sh --heal-unhealthy >/dev/null 2>&1 || logger -t ${SITE_NAME}-cron "autoheal check failed"
EOF
  chmod 644 "${AUTOHEAL_CRON_FILE}" 2>/dev/null || true
}

install_edge_refresh_cron() {
  cat > "${EDGE_CRON_FILE}" <<EOF
# Weekly Cloudflare real-IP and Origin Pull CA refresh. Managed by deploy.sh.
15 4 * * 0 root bash ${PROJECT_DIR}/deploy.sh --refresh-edge >/dev/null 2>&1 || logger -t ${SITE_NAME}-cron "edge refresh failed"
EOF
  chmod 644 "${EDGE_CRON_FILE}" 2>/dev/null || true
}

save_autoheal_evidence() {
  local docker_bin="$1" name="$2" dir="${AUTOHEAL_EVIDENCE_DIR}" file
  mkdir -p "${dir}" 2>/dev/null || return 1
  file="${dir}/${name}-$(date -u +%Y%m%dT%H%M%SZ).log"
  {
    echo "# ${name} unhealthy at $(date -u +%Y-%m-%dT%H:%M:%SZ)"
    echo "# health probes (newest last):"
    ${docker_bin} inspect --format '{{range .State.Health.Log}}{{.Start}} exit={{.ExitCode}} {{.Output}}{{println}}{{end}}' "${name}" 2>&1
    echo "# log, last 15 minutes (capped at 2000 lines):"
    ${docker_bin} logs --timestamps --since 15m "${name}" 2>&1 | tail -n 2000
  } > "${file}" 2>/dev/null || return 1
  ls -1t "${dir}"/*.log 2>/dev/null | tail -n +"$((AUTOHEAL_EVIDENCE_KEEP + 1))" | xargs -r rm -f
  echo "${file}"
}

heal_unhealthy_containers() {
  local docker_bin="${DOCKER:-docker}" logger_bin="${LOGGER:-logger}"
  local project names name evidence note
  project="$(compose_project_name)"
  names=$(${docker_bin} ps --filter "health=unhealthy" --filter "label=com.docker.compose.project=${project}" --format '{{.Names}}' 2>/dev/null) || return 0
  [ -n "${names}" ] || return 0
  for name in ${names}; do
    evidence=$(save_autoheal_evidence "${docker_bin}" "${name}") || evidence=""
    note="${evidence:+; evidence ${evidence}}"
    if ${docker_bin} restart -t "${AUTOHEAL_STOP_SECONDS}" "${name}" >/dev/null 2>&1; then
      ${logger_bin} -t "${SITE_NAME}-autoheal" "restarted ${name}: Docker reported unhealthy${note}" 2>/dev/null || true
      log "autoheal: restarted ${name} (unhealthy)${note}"
    else
      ${logger_bin} -t "${SITE_NAME}-autoheal" "restart of unhealthy ${name} failed${note}" 2>/dev/null || true
      warn "autoheal: restart of ${name} failed${note}"
    fi
  done
}

assert_build_memory() {
  local avail_mb swap_free_mb usable_swap_mb effective_mb
  avail_mb=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
  [ "${avail_mb}" -gt 0 ] || return 0
  swap_free_mb=$(awk '/SwapFree/ {print int($2/1024)}' /proc/meminfo 2>/dev/null || echo 0)
  usable_swap_mb=$((swap_free_mb * 8 / 10))
  effective_mb=$((avail_mb + usable_swap_mb))
  log "[mem] MemAvailable=${avail_mb}MB + usable swap=${usable_swap_mb}MB = ${effective_mb}MB (floor=${BUILD_MEM_FLOOR_MB}MB)"
  if [ "${effective_mb}" -lt "${BUILD_MEM_FLOOR_MB}" ]; then
    warn "[mem] available headroom (${effective_mb}MB) is below ${BUILD_MEM_FLOOR_MB}MB; build may be slow"
  fi
}

# --- unprivileged render/posture self-test -----------------------------------
_self_test_assert() {
  local label="$1" text="$2" mode="$3" needle="$4"
  if [ "$mode" = "has" ]; then
    printf '%s\n' "$text" | grep -F -- "$needle" >/dev/null || { echo "FAIL [${label}]: expected '${needle}'" >&2; return 1; }
  else
    printf '%s\n' "$text" | grep -F -- "$needle" >/dev/null && { echo "FAIL [${label}]: unexpected '${needle}'" >&2; return 1; }
  fi
  return 0
}

run_render_self_test() {
  local tmpdir; tmpdir="$(mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '${tmpdir}'" RETURN

  # Isolate nginx directory scans completely from the host's live /etc/nginx.
  local NGINX_SITES_DIR="${tmpdir}/sites-enabled"
  local NGINX_CONFD_DIR="${tmpdir}/conf.d"
  local NGINX_CONF="${tmpdir}/nginx.conf"
  mkdir -p "${NGINX_SITES_DIR}" "${NGINX_CONFD_DIR}"
  : > "${NGINX_CONF}"

  local DOMAIN="mayinsa.com" WWW_DOMAIN="www.mayinsa.com" PORT="8080"
  local SITE_NAME="mayinsa" ENABLE_CATCHALL="auto" REDIRECT_HTTP_TO_HTTPS="false"
  local TLS_MODE="origin" TLS_CERT_PATH="${tmpdir}/origin.pem" TLS_KEY_PATH="${tmpdir}/origin.key"
  local CF_REALIP_CONF="${tmpdir}/realip.conf" DENYLIST_CONF="${tmpdir}/deny.conf"
  local AOP_CA_CONF="${tmpdir}/aop.pem" CF_AUTHENTICATED_ORIGIN_PULL="false"
  local CDN_POSTURE="behind" BEHIND_CF="yes" REALIP_TRUSTED="1"
  local NGINX_SITE_ENABLED="${NGINX_SITES_DIR}/mayinsa.conf"

  echo "set_real_ip_from 104.16.0.0/13;" > "$CF_REALIP_CONF"
  echo "real_ip_header CF-Connecting-IP;" >> "$CF_REALIP_CONF"
  : > "$TLS_CERT_PATH"; : > "$TLS_KEY_PATH"; : > "$AOP_CA_CONF"

  # 1. Dedicated + behind CDN + trusted ranges
  local out
  out="$(render_vhost full)"
  _self_test_assert "behind:realip" "$out" has "include ${CF_REALIP_CONF};"
  _self_test_assert "behind:denylist" "$out" has "include ${DENYLIST_CONF};"
  _self_test_assert "behind:limit_key" "$out" has 'limit_req_zone $binary_remote_addr zone=mayinsa_edge'
  _self_test_assert "behind:www_location_redirect" "$out" has 'location / { return 301 https://mayinsa.com$request_uri; }'
  _self_test_assert "behind:catchall" "$out" has "listen 443 ssl http2 default_server;"
  _self_test_assert "behind:no_aop_by_default" "$out" lacks "ssl_verify_client on;"
  _self_test_assert "behind:mcp_nobuffer" "$out" has "proxy_buffering off;"
  _self_test_assert "behind:acme_priority" "$out" has "location ^~ /.well-known/acme-challenge/"
  _self_test_assert "behind:server_tokens_off" "$out" has "server_tokens off;"
  _self_test_assert "behind:hsts" "$out" has 'Strict-Transport-Security "max-age=31536000; includeSubDomains; preload"'
  _self_test_assert "behind:permissions_policy" "$out" has "Permissions-Policy"
  _self_test_assert "behind:anchored_dockerfile" "$out" has 'location ~* ^/dockerfile($|[?/])'

  # 2. Direct posture: real-IP header NOT trusted (anti-spoof), AOP fails open
  CDN_POSTURE="direct"; BEHIND_CF="no"; REALIP_TRUSTED="1"; CF_AUTHENTICATED_ORIGIN_PULL="true"
  out="$(render_vhost full)"
  _self_test_assert "direct:no_realip" "$out" lacks "include ${CF_REALIP_CONF};"
  _self_test_assert "direct:denylist_active" "$out" has "include ${DENYLIST_CONF};"
  _self_test_assert "direct:limit_active" "$out" has 'limit_req_zone $binary_remote_addr zone=mayinsa_edge'
  _self_test_assert "direct:aop_fail_open" "$out" lacks "ssl_verify_client on;"

  # 3. Behind CDN + NO trust ranges (fail-safe): denylist inert, rate-limit disabled
  CDN_POSTURE="behind"; BEHIND_CF="yes"; REALIP_TRUSTED="0"; CF_AUTHENTICATED_ORIGIN_PULL="true"
  out="$(render_vhost full)"
  _self_test_assert "untrusted:denylist_inert" "$out" lacks "include ${DENYLIST_CONF};"
  _self_test_assert "untrusted:limit_disabled" "$out" has 'limit_req_zone "" zone=mayinsa_edge'
  _self_test_assert "untrusted:aop_active_when_behind" "$out" has "ssl_verify_client on;"

  # 4. Co-hosted auto-detection via conf.d neighbor owning default_server & http real_ip_header
  REALIP_TRUSTED="1"; CF_AUTHENTICATED_ORIGIN_PULL="false"; WWW_DOMAIN=""
  printf 'real_ip_header CF-Connecting-IP;\nserver { listen 80 default_server; }\n' > "${NGINX_CONFD_DIR}/neighbor.conf"
  out="$(render_vhost full)"
  _self_test_assert "cohosted:no_default_server" "$out" lacks "default_server"
  _self_test_assert "cohosted:server_realip" "$out" has "    include ${CF_REALIP_CONF};"

  # 5. Committed Cloudflare fallback bundle exists and parses valid IPv4 + IPv6 CIDRs
  [ -s "${BUNDLED_CF_V4}" ] || { echo "FAIL [bundle]: missing ${BUNDLED_CF_V4}" >&2; return 1; }
  [ -s "${BUNDLED_CF_V6}" ] || { echo "FAIL [bundle]: missing ${BUNDLED_CF_V6}" >&2; return 1; }
  [ -n "$(_extract_cidrs_v4 "$(cat "${BUNDLED_CF_V4}")")" ] || { echo "FAIL [bundle]: no IPv4 CIDRs" >&2; return 1; }
  [ -n "$(_extract_cidrs_v6 "$(cat "${BUNDLED_CF_V6}")")" ] || { echo "FAIL [bundle]: no IPv6 CIDRs" >&2; return 1; }

  # 6. Split-host static marketing site render invariants
  rm -f "${NGINX_CONFD_DIR}/neighbor.conf"
  STATIC_SITE_DOMAIN="mayinsa.com"; STATIC_SITE_WWW="www.mayinsa.com"
  REALIP_TRUSTED="1"; CDN_POSTURE="behind"; BEHIND_CF="yes"; CF_AUTHENTICATED_ORIGIN_PULL="false"
  out="$(render_static_site_vhost full)"
  _self_test_assert "static:blocked_guard" "$out" has 'if ($mayinsa_blocked) { return 444; }'
  _self_test_assert "static:rate_limit" "$out" has 'limit_req zone=mayinsa_edge'
  _self_test_assert "static:probe_log" "$out" has 'mayinsa-probes.log'
  _self_test_assert "static:acme_webroot" "$out" has 'location ^~ /.well-known/acme-challenge/'
  _self_test_assert "static:gzip_vary" "$out" has 'gzip_vary on;'
  _self_test_assert "static:asset_csp" "$out" has "default-src 'none'; frame-ancestors 'none'"
  _self_test_assert "static:no_dup_expires" "$out" lacks 'expires 365d;'
  _self_test_assert "static:no_default_server" "$out" lacks 'default_server'
  _self_test_assert "static:clean_html_urls" "$out" has 'try_files $uri $uri.html $uri/ =404;'

  echo "deploy.sh self-test PASSED (6/6 posture, bundle & static-site suites)"
}

# ============================================================================
# main
# ============================================================================
main() {
  parse_args "$@"

  case "${ACTION}" in
    self-test)
      run_render_self_test
      exit 0
      ;;
    init)
      adopt_env_file .env
      init_env
      if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
        adopt_bundled_db
      fi
      ensure_bundled_db_creds init
      exit 0
      ;;
    heal)
      require_root
      acquire_deploy_lock quiet
      load_env_file .env
      heal_unhealthy_containers
      exit 0
      ;;
    backup-db)
      require_root
      acquire_deploy_lock
      load_env_file .env
      backup_bundled_db "docker compose -f ${COMPOSE_FILE}" "daily" strict
      exit 0
      ;;
    restore-test)
      require_root
      acquire_deploy_lock
      load_env_file .env
      restore_test_bundled_db "docker compose -f ${COMPOSE_FILE}"
      exit 0
      ;;
    refresh-edge)
      require_root
      acquire_deploy_lock
      load_env_file .env
      DOMAIN="${DOMAIN:-localhost}"
      local before after
      before=$(sha256sum "${CF_REALIP_CONF}" 2>/dev/null | cut -d' ' -f1 || true)
      ensure_cdn_posture_and_aop
      after=$(sha256sum "${CF_REALIP_CONF}" 2>/dev/null | cut -d' ' -f1 || true)
      if [ "${before}" != "${after}" ]; then
        if /usr/sbin/nginx -t >/dev/null 2>&1 && systemctl reload nginx >/dev/null 2>&1; then
          log "edge refresh: Cloudflare real-IP ranges changed; nginx reloaded"
        else
          warn "edge refresh: real-IP ranges changed but nginx -t / reload failed"
        fi
        [ "$SKIP_HARDEN" != "1" ] && configure_http_fail2ban_jails
      fi
      exit 0
      ;;
  esac

  require_root
  log "===== ${SITE_NAME} deploy $(date -u '+%Y-%m-%dT%H:%M:%SZ') (log: ${DEPLOY_LOG}) ====="
  run_render_self_test >/dev/null
  acquire_deploy_lock

  # --- .env (seed + legacy adopt) --------------------------------------------
  [ -f .env ] || { log "first run: seeding .env"; init_env; }
  adopt_env_file .env
  load_env_file .env

  # --- system packages (Docker, Compose v2, nginx, certbot, fail2ban, ufw) ---
  ensure_packages
  command -v docker >/dev/null 2>&1 || die "docker not found on PATH"
  docker compose version >/dev/null 2>&1 || die "'docker compose' (v2) not available"
  docker info >/dev/null 2>&1 || die "docker daemon is not reachable"
  [ -f "$COMPOSE_FILE" ] || die "compose file '$COMPOSE_FILE' not found"
  local DC="docker compose -f ${COMPOSE_FILE}"

  # Pin existing legacy DB first; otherwise generate strong DB creds on fresh host.
  adopt_bundled_db
  ensure_bundled_db_creds strict
  load_env_file .env

  # --- git sync + self re-exec -----------------------------------------------
  if [ "$SKIP_GIT_SYNC" != "1" ] && [ -d .git ]; then
    log "syncing ${GITHUB_REMOTE}/${GITHUB_BRANCH} (hard reset)"
    git fetch --prune "$GITHUB_REMOTE" || die "git fetch failed -- check server git auth (docs/ops/deploying.md)"
    git reset --hard "${GITHUB_REMOTE}/${GITHUB_BRANCH}"
  else
    warn "skipping git sync"
  fi
  if [ -z "${DEPLOY_REEXECED:-}" ] && [ -n "$DEPLOY_SELF_HASH_LAUNCH" ]; then
    local new_hash
    new_hash="$(sha256sum "$DEPLOY_SELF_PATH" 2>/dev/null | cut -d' ' -f1 || true)"
    if [ -n "$new_hash" ] && [ "$new_hash" != "$DEPLOY_SELF_HASH_LAUNCH" ]; then
      log "deploy.sh changed upstream; re-executing"
      exec 9>&- 2>/dev/null || true
      DEPLOY_REEXECED=1 NO_CACHE="${NO_CACHE}" SKIP_GIT_SYNC="1" \
        SKIP_EDGE="${SKIP_EDGE}" SKIP_HARDEN="${SKIP_HARDEN}" \
        exec bash "$DEPLOY_SELF_PATH" "$@"
    fi
  fi

  # --- firewall + host hardening ---------------------------------------------
  ensure_firewall
  harden_host

  # --- security: fail-closed + auto-secrets on a public domain ---------------
  if ! is_local_domain "${DOMAIN:-localhost}"; then
    if [ -z "${API_TOKEN:-}" ] && ! is_truthy "${ALLOW_INSECURE:-false}"; then
      upsert_env_var API_TOKEN "$(gen_token)"
      export API_TOKEN="$(own_get API_TOKEN)"
      log "generated API_TOKEN -> .env"
    fi
    if [ -z "$(own_get JWT_SECRET)" ]; then
      upsert_env_var JWT_SECRET "$(gen_token)"
      export JWT_SECRET="$(own_get JWT_SECRET)"
      log "generated JWT_SECRET -> .env"
    fi
    if [ -z "$(own_get UVICORN_WORKERS)" ]; then
      upsert_env_var UVICORN_WORKERS "2"
      export UVICORN_WORKERS="2"
    fi
  fi

  # --- build (serial, memory-guarded, classic builder) -----------------------
  assert_build_memory
  export COMPOSE_BAKE=false
  local app_build_flags="" comp_build_flags=""
  if [ "${NO_CACHE}" = "yes" ]; then
    app_build_flags="--no-cache --pull"
    # When WITH_EMBEDDINGS=0, compactor shares the exact same Dockerfile & build args
    # as app, so it can reuse the freshly built layers instead of rebuilding from scratch.
    [ "${WITH_EMBEDDINGS}" = "1" ] && comp_build_flags="--no-cache --pull"
    log "building images serially (full rebuild, embeddings=${WITH_EMBEDDINGS})"
  else
    log "building images serially (cached, embeddings=${WITH_EMBEDDINGS})"
  fi
  # shellcheck disable=SC2086
  $DC build ${app_build_flags} --build-arg WITH_EMBEDDINGS="${WITH_EMBEDDINGS}" app
  # shellcheck disable=SC2086
  $DC build ${comp_build_flags} --build-arg WITH_EMBEDDINGS="${WITH_EMBEDDINGS}" compactor

  # --- database + redis up + wait --------------------------------------------
  log "starting database + redis and waiting for health"
  $DC up -d db redis
  local i
  for i in $(seq 1 60); do
    [ "$($DC ps db --format '{{.Health}}' 2>/dev/null || echo '')" = "healthy" ] && break
    [ "$i" = "60" ] && { $DC logs --tail=50 db; die "database did not become healthy"; }
    sleep 2
  done

  # --- pre-migration backup (verified) ---------------------------------------
  if is_external_db; then
    log "pre-migration bundled DB backup skipped (external DATABASE_URL configured)"
  else
    backup_bundled_db "$DC" "pre-migrate" best-effort
  fi

  # --- schema migrations (stage 1) -------------------------------------------
  log "applying schema migrations"
  if [ "${EMBEDDINGS:-off}" = "on" ] || [ "${WITH_EMBEDDINGS}" = "1" ]; then
    $DC run --rm -e EMBEDDINGS=on app mayinsa-migrate --all
  else
    $DC run --rm app mayinsa-migrate
  fi

  # --- app + compactor -------------------------------------------------------
  log "starting app + compactor + redis"
  $DC up -d --remove-orphans db redis app compactor

  # --- app health (local) ----------------------------------------------------
  log "app health check (up to ${HEALTH_RETRIES} tries)"
  local port="${PORT:-8080}" healthy=0 health_body=""
  for i in $(seq 1 "$HEALTH_RETRIES"); do
    if health_body=$(curl -fsS --max-time 5 "http://127.0.0.1:${port}/health" 2>/dev/null) \
       && printf '%s' "$health_body" | grep -F '"ok"' >/dev/null; then
      healthy=1; break
    fi
    sleep 2
  done
  [ "$healthy" = "1" ] || { $DC logs --tail=60 app; die "app health check failed"; }
  log "app healthy on 127.0.0.1:${port} (${health_body})"

  # --- post-deploy migrations (stage 2) --------------------------------------
  log "settling post-deploy migrations"
  local release_sha pd_out
  release_sha="$(git rev-parse HEAD 2>/dev/null || echo unknown)"
  if pd_out=$($DC exec -T app mayinsa-migrate --post-deploy --release-sha "$release_sha" 2>&1); then
    printf '%s\n' "$pd_out" | while IFS= read -r line; do log "  ${line}"; done
    log "post-deploy migrations: settled"
  else
    printf '%s\n' "$pd_out" | while IFS= read -r line; do log "  ${line}"; done
    warn "a post-deploy migration did not settle (release is live; retries next deploy)"
    warn "  re-run by hand: $DC exec -T app mayinsa-migrate --post-deploy"
  fi

  # --- edge: nginx + TLS (+ optional split-host static site) -----------------
  provision_edge
  provision_static_site

  # --- operational crons (daily DB backup, autoheal, weekly edge refresh) ----
  install_backup_cron
  install_autoheal_cron
  install_edge_refresh_cron

  # --- public health verification (best-effort) ------------------------------
  local domain="${DOMAIN:-localhost}" oauth_meta=""
  if [ "$SKIP_EDGE" != "1" ] && ! is_local_domain "$domain" && cert_exists 2>/dev/null; then
    if curl -fsS --max-time 10 "https://${domain}/health" >/dev/null 2>&1; then
      log "public endpoint healthy: https://${domain}/health"
      if is_truthy "${OAUTH_ENABLED:-true}"; then
        oauth_meta="$(curl -fsS --max-time 10 "https://${domain}/.well-known/oauth-protected-resource" 2>/dev/null || true)"
        if printf '%s' "${oauth_meta}" | grep -F "https://${domain}" >/dev/null; then
          log "OAuth metadata verified: https://${domain}/.well-known/oauth-protected-resource"
        else
          warn "OAuth metadata check did not match https://${domain}"
        fi
      fi
    else
      warn "public health not green yet -- ensure Cloudflare SSL/TLS mode is 'Full (strict)' for ${domain}"
    fi
  fi

  echo
  log "deployed."
  log "  local:  http://127.0.0.1:${port}/health"
  log "  public: https://${domain}/mcp   (bearer: grep API_TOKEN .env)"
  $DC ps --format "table {{.Name}}\t{{.Status}}\t{{.Ports}}" 2>/dev/null || $DC ps || true
}

main "$@"
