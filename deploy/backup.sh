# shellcheck shell=bash
# Backups of the bundled Postgres, the copy that leaves the server, and restoring.
# Sourced by deploy.sh.
#
# Three things are kept in BACKUP_DIR for DB_BACKUP_RETENTION days:
#   daily-*.sql, pre-migrate-*.sql   the content, readable by any Postgres
#   base-*.tar.gz                    the database's files
#   log/<volume>/                    everything written since, a few minutes behind
# A base and the log after it bring the database back to any minute in between.
#
# With the CLOUDFLARE_BACKUP_ lines in .env filled in, the same goes to that bucket, one folder
# for each kind, locked with BACKUP_KEY. Nothing leaves unlocked. `./deploy.sh connect-backups`
# makes the key and tries it all.

BACKUP_DIR="${BACKUP_DIR:-${PROJECT_DIR}/backups}"
DB_BACKUP_RETENTION="${DB_BACKUP_RETENTION:-14}"
BUCKET_SETTINGS="CLOUDFLARE_BACKUP_BUCKET CLOUDFLARE_BACKUP_ENDPOINT CLOUDFLARE_BACKUP_ACCESS_KEY_ID CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY"
OUTSIDE=""                                   # the bucket as rclone names it, from .env by use_bucket
BACKUP_LOG_SECONDS="${BACKUP_LOG_SECONDS:-300}"
BACKUP_CRON_FILE="${BACKUP_CRON_FILE:-/etc/cron.d/${SITE_NAME}-db-backup}"
export RCLONE_LOG_LEVEL="${RCLONE_LOG_LEVEL:-ERROR}" # it has no settings file here and says so each time
RESTORE_FROM=""; RESTORE_UNTIL=""; RESTORE_DATABASE=""
RESTORE_MARK="${STATE_DIR}/restoring" # there while nobody can say which database is the right one

_stamp() { date -u +%Y%m%d-%H%M%S; }
note_done() { mkdir -p "${STATE_DIR}" && date +%s > "${STATE_DIR}/done-$1"; } # when each job last did good work

# --- the content, once a day and before every migration ------------------------------
# What the restored copy is compared with: tables, columns, indexes, triggers, functions,
# row security and rights.
SHAPE_SQL="
SELECT 'table ' || relname || ' row-security=' || relrowsecurity || '/' || relforcerowsecurity || ' rights='
       || array_to_string(ARRAY(SELECT x::text FROM unnest(coalesce(relacl, acldefault('r', relowner))) x ORDER BY 1), ',')
  FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind IN ('r', 'p')
UNION ALL
SELECT 'column ' || c.relname || '.' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod) || ' required=' || a.attnotnull
  FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid
 WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p') AND a.attnum > 0 AND NOT a.attisdropped
UNION ALL
SELECT 'policy ' || tablename || '.' || policyname || ' ' || permissive || ' ' || cmd || ' ' || roles::text
       || ' using=' || coalesce(qual, '') || ' check=' || coalesce(with_check, '')
  FROM pg_policies WHERE schemaname = 'public'
UNION ALL
SELECT 'index ' || indexdef FROM pg_indexes WHERE schemaname = 'public'
UNION ALL
SELECT 'trigger ' || pg_get_triggerdef(t.oid)
  FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
 WHERE c.relnamespace = 'public'::regnamespace AND NOT t.tgisinternal
UNION ALL
SELECT 'function ' || p.oid::regprocedure || ' ' || md5(pg_get_functiondef(p.oid))
  FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'
   AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
ORDER BY 1"
# An unlogged table is a shortcut the service makes again by itself: no backup holds its rows.
COUNT_SQL="
SELECT relname || ' ' || (xpath('/row/n/text()', query_to_xml(format('SELECT count(*) AS n FROM public.%I', relname), false, true, '')))[1]::text
  FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' AND relpersistence <> 'u' ORDER BY 1"

_ask_db() { # _ask_db <dc-cmd> <database> <sql>
  $1 exec -T db psql -U "${DB_USER:-mayinsa}" -d "$2" -v ON_ERROR_STOP=1 -tAc "$3" </dev/null
}

# A database that is being set up for the first time answers inside its container, stops and starts
# again. Only the one that stays also answers over the network.
wait_for_db() { # wait_for_db <dc-cmd>
  local i
  for i in $(seq 1 60); do
    [ "$($1 ps db --format '{{.Health}}' 2>/dev/null || echo '')" = "healthy" ] \
      && $1 exec -T db pg_isready -q -h 127.0.0.1 </dev/null && return 0
    sleep 2
  done
  $1 logs --tail=50 db; die "database did not become healthy"
}

_describe_db() { # _describe_db <dc-cmd> <database> <shape|counts> <file>
  local sql="${COUNT_SQL}"; [ "$3" = "shape" ] && sql="${SHAPE_SQL}"
  _ask_db "$1" "$2" "${sql}" > "$4" 2>/dev/null
}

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
  local out tmp errf db_user db_name
  out="${BACKUP_DIR}/${prefix}-$(_stamp).sql"
  tmp="${out}.tmp"
  errf=$(mktemp)
  db_user="${DB_USER:-mayinsa}"
  db_name="${DB_NAME:-mayinsa}"
  # Counted before and after: people keep writing meanwhile, so the copy lies in between.
  mkdir -p "${out%.sql}.check"
  _describe_db "$dc" "$db_name" shape "${out%.sql}.check/shape" || true
  _describe_db "$dc" "$db_name" counts "${out%.sql}.check/before" || true
  if {
    printf '%s\n' "DO \$\$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mayinsa_rls') THEN CREATE ROLE mayinsa_rls NOLOGIN NOBYPASSRLS; END IF; END \$\$;" \
      && $dc exec -T db pg_dump --no-unlogged-table-data -U "${db_user}" "${db_name}"
  } > "${tmp}" 2>"${errf}" \
     && [ -s "${tmp}" ] && grep -q "PostgreSQL database dump complete" "${tmp}"; then
    rm -f "${errf}"
    _describe_db "$dc" "$db_name" counts "${out%.sql}.check/after" || true
    mv "${tmp}" "${out}"
    chmod 600 "${out}" || true
    log "DB backup verified -> ${out} ($(wc -c < "${out}") bytes)"
    note_done backup
    send_outside "${out}" || true
    find "$BACKUP_DIR" -maxdepth 1 -name "${prefix}-*.sql" -mtime +"$DB_BACKUP_RETENTION" -delete 2>/dev/null || true
    find "$BACKUP_DIR" -maxdepth 1 -name "${prefix}-*.check" -mtime +"$DB_BACKUP_RETENTION" -exec rm -rf {} + 2>/dev/null || true
  else
    local err_msg; err_msg="$(head -n 3 "${errf}" 2>/dev/null | tr '\n' ' ' || true)"
    rm -f "${tmp}" "${errf}" 2>/dev/null || true
    rm -rf "${out%.sql}.check"
    if [ "$mode" = "strict" ]; then
      die "DB backup failed (${err_msg:-incomplete dump})"
    fi
    warn "DB backup skipped or failed (${err_msg:-external DB or pg_dump unavailable})"
  fi
}

# --- the database's own files and log -------------------------------------------------
# Postgres hands over each finished piece of its log, and finishes one at least every
# BACKUP_LOG_SECONDS while there is something to write. The setting only takes effect
# when Postgres starts, so the deploy that brings it restarts the database once.
ensure_log_copy() {
  is_external_db && return 0
  local dir; dir="${BACKUP_DIR}/log/${DB_VOLUME:-mayinsa_pgdata}"
  mkdir -p "${dir}"
  chmod 700 "${BACKUP_DIR}" "${BACKUP_DIR}/log" "${dir}"
  chown 999:999 "${dir}" # postgres inside the container
  dir="$(cd "${dir}" && pwd)"
  if [ "$(own_get PG_LOG_COPY)" != "on" ]; then
    upsert_env_var PG_LOG_COPY on
    log "the database copies its log from now on (it restarts once for that)"
  fi
  upsert_env_var PG_LOG_DIR "${dir}"
  upsert_env_var PG_LOG_SECONDS "${BACKUP_LOG_SECONDS}"
  export PG_LOG_COPY=on PG_LOG_DIR="${dir}" PG_LOG_SECONDS="${BACKUP_LOG_SECONDS}"
}

# The number Postgres gave this database when it was created; a restored one keeps it. In the
# names of bases and log bundles it keeps apart two databases that were sent to one place,
# whose log files have the same names.
_database_id() {
  local id; id="$(_ask_db "$DC" postgres 'SELECT system_identifier FROM pg_control_system()' 2>/dev/null || true)"
  if [ -n "${id}" ]; then echo "${id}" > "${PG_LOG_DIR}/.id"; else id="$(cat "${PG_LOG_DIR}/.id" 2>/dev/null || true)"; fi
  [ -n "${id}" ] && echo "${id}"
}

# The place in time to go back to exists from the first deploy on, not from the first night.
# Another volume gets one of its own at once: after a restore is undone, the log holds both
# what the restored database wrote and what this one writes, and only a new base tells them apart.
ensure_base() {
  if ls "${BACKUP_DIR}"/base-*.tar.gz >/dev/null 2>&1 \
     && [ "$(cat "${STATE_DIR}/base-volume" 2>/dev/null || true)" = "${DB_VOLUME:-mayinsa_pgdata}" ]; then return 0; fi
  backup_base "$DC" || die "there is no copy of the database to go back to, so nothing was changed"
}

# The same build of Postgres for as long as this database lives: another one can sort text
# differently, and its files with their indexes are what a restore brings back. .env leaves
# the server with the backups, so a new server gets the same.
pin_db_image() {
  [ -z "$(own_get DB_IMAGE)" ] || return 0
  local running image; running="$($DC ps -aq db 2>/dev/null | head -n 1)"
  if [ -n "${running}" ]; then
    image="$(docker inspect --format '{{.Image}}' "${running}")"
  else
    image="pgvector/pgvector:pg16"
    docker pull -q "${image}" >/dev/null || return 0 # starting the database says why
  fi
  image="$(docker image inspect --format '{{index .RepoDigests 0}}' "${image}" 2>/dev/null || true)"
  [ -n "${image}" ] || { warn "the exact build of Postgres is not known, so a new server may get another"; return 0; }
  upsert_env_var DB_IMAGE "${image}"; export DB_IMAGE="${image}"
  log "this database stays on ${image}"
}

# Whoever changes DB_PASSWORD in .env means the database's password: it has one of its own,
# and the address the app uses holds a copy.
align_db_password() {
  local url wanted user; url="$(own_get DATABASE_URL)"; wanted="$(own_get DB_PASSWORD)"
  [[ -n "${wanted}" && "${url}" == *://*:*@db:* ]] || return 0
  user="${url#*://}"; user="${user%%:*}"
  [ "${url}" != "${url%%://*}://${user}:${wanted}@${url##*@}" ] || return 0
  if ! [[ "${wanted}" =~ ^[A-Za-z0-9._~-]+$ ]]; then # an address would have to spell it differently
    warn "DB_PASSWORD holds more than letters, digits and . _ ~ - so the password stays as DATABASE_URL has it. Make one with: openssl rand -hex 32"
    return 0
  fi
  log "changing the database's password to DB_PASSWORD"
  printf "ALTER ROLE \"%s\" PASSWORD '%s';\n" "${user}" "${wanted}" \
    | $DC exec -T db psql -U "${user}" -d postgres -v ON_ERROR_STOP=1 >/dev/null \
    || die "the database did not take the new password, so nothing was changed"
  url="${url%%://*}://${user}:${wanted}@${url##*@}"
  upsert_env_var DATABASE_URL "${url}"; export DATABASE_URL="${url}"
}

backup_base() { # backup_base <dc-cmd>
  local out tmp id
  id="$(_database_id)" || { warn "copying the database's files failed: it does not answer"; return 1; }
  out="${BACKUP_DIR}/base-$(_stamp).${id}.tar.gz"; tmp="${out}.tmp"
  if ! $1 exec -T db pg_basebackup -U "${DB_USER:-mayinsa}" -D - -Ft -X fetch --checkpoint=fast </dev/null 2>"${tmp}.err" \
       | gzip -c > "${tmp}" || [ ! -s "${tmp}" ]; then
    warn "copying the database's files failed: $(tail -n 2 "${tmp}.err" | tr '\n' ' ')"
    rm -f "${tmp}" "${tmp}.err"
    return 1
  fi
  rm -f "${tmp}.err"
  chmod 600 "${tmp}"; mv "${tmp}" "${out}"
  log "database files copied -> ${out} ($(wc -c < "${out}") bytes)"
  note_done base; echo "${DB_VOLUME:-mayinsa_pgdata}" > "${STATE_DIR}/base-volume"
  send_outside "${out}" || true
  find "${BACKUP_DIR}" -maxdepth 1 -name 'base-*.tar.gz' -mtime +"${DB_BACKUP_RETENTION}" -delete
  # The log is only of use after a base. An hour is kept before the oldest, to be sure.
  local oldest; oldest="$(ls -1tr "${BACKUP_DIR}"/base-*.tar.gz | head -n 1)"
  find "${BACKUP_DIR}/log" -type f -name '*.gz' \
    -mmin +"$(( ($(date +%s) - $(stat -c %Y "${oldest}")) / 60 + 60 ))" -delete 2>/dev/null || true
}

# --- the copy that leaves the server ---------------------------------------------------
_missing() { # _missing <setting>... ; the ones .env leaves empty
  local name out=""
  for name in "$@"; do [ -n "${!name:-}" ] || out="${out:+${out}, }${name}"; done
  echo "${out}"
}

# rclone reads its sign-in from names of its own. They are filled in here, so that .env holds
# only names that say what they are for.
use_bucket() {
  ensure_installed age age && ensure_installed rclone rclone || return 1
  local address="${CLOUDFLARE_BACKUP_ENDPOINT%/}"
  OUTSIDE="outside:${CLOUDFLARE_BACKUP_BUCKET}"
  export RCLONE_CONFIG_OUTSIDE_TYPE="s3" RCLONE_CONFIG_OUTSIDE_NO_CHECK_BUCKET="true" RCLONE_CONFIG_OUTSIDE_PROVIDER="Other"
  if [[ "${address}" == *.r2.cloudflarestorage.com* ]]; then
    # rclone looks at an upload again by its version, which R2 does not offer. R2 checks the MD5 sent along before it says yes, so nothing is lost.
    export RCLONE_CONFIG_OUTSIDE_PROVIDER="Cloudflare" RCLONE_CONFIG_OUTSIDE_NO_HEAD="true"
  fi
  export RCLONE_CONFIG_OUTSIDE_ENDPOINT="${address%"/${CLOUDFLARE_BACKUP_BUCKET}"}" # Cloudflare also shows it with the bucket
  export RCLONE_CONFIG_OUTSIDE_ACCESS_KEY_ID="${CLOUDFLARE_BACKUP_ACCESS_KEY_ID}"
  export RCLONE_CONFIG_OUTSIDE_SECRET_ACCESS_KEY="${CLOUDFLARE_BACKUP_SECRET_ACCESS_KEY}"
}

outside_is_set() { # says why nothing is sent
  if [ -z "${CLOUDFLARE_BACKUP_BUCKET:-}" ]; then
    return 1
  fi
  # shellcheck disable=SC2086
  local missing; missing="$(_missing ${BUCKET_SETTINGS} BACKUP_KEY)"
  if [ -n "${missing}" ]; then
    warn "no backup left this server. Missing in .env: ${missing}. Then run ./deploy.sh connect-backups"
    return 1
  fi
  use_bucket
}

# One server sends to a bucket. With two, a restore would find the other one's database, so the
# bucket says whose it is and nobody else writes there. Only connect-backups takes it over.
_server_number() {
  [ -s "${STATE_DIR}/server-number" ] || { mkdir -p "${STATE_DIR}"; gen_token | cut -c1-16 > "${STATE_DIR}/server-number"; }
  cat "${STATE_DIR}/server-number"
}

_take_bucket() {
  local mark rc=0; mark="$(mktemp "${BACKUP_DIR}/.sending.XXXXXX")"
  echo "$(_server_number) $(hostname)" > "${mark}"
  rclone copyto --retries 3 "${mark}" "${OUTSIDE}/server.txt" || rc=1
  rm -f "${mark}"
  [ "${rc}" = "0" ] && BUCKET_IS_OURS=1
}

_list_outside() { # _list_outside <kind> ; the names of one kind, also when there are none
  rclone lsf --files-only -R --include "/$1/*" "${OUTSIDE}"
}

may_send() { # says why nothing is sent
  outside_is_set || return 1
  [ -z "${BUCKET_IS_OURS:-}" ] || return 0
  local owner held id
  owner="$(rclone cat --include /server.txt "${OUTSIDE}")" \
    || { warn "nothing was sent: ${CLOUDFLARE_BACKUP_BUCKET} cannot be read"; return 1; }
  if [ -n "${owner}" ]; then
    if [ "${owner%% *}" = "$(_server_number)" ]; then BUCKET_IS_OURS=1; return 0; fi
    warn "nothing was sent: the server ${owner#* } keeps its backups in ${CLOUDFLARE_BACKUP_BUCKET}. If this server takes its place, run ./deploy.sh connect-backups. If not, give this one a bucket of its own"
    return 1
  fi
  # Nobody's yet. It becomes ours when it is empty or already holds this very database.
  held="$(_list_outside base)" || return 1
  id="$(_database_id || true)"
  if [ -n "${held}" ] && ! grep -qF ".${id:-none}." <<<"${held}"; then
    warn "nothing was sent: ${CLOUDFLARE_BACKUP_BUCKET} holds the backups of another database. If this server takes its place, run ./deploy.sh connect-backups"
    return 1
  fi
  _take_bucket || { warn "could not write to ${CLOUDFLARE_BACKUP_BUCKET}"; return 1; }
}

# The key reaches age through a pipe: as an argument, every program here could read it.
_lock_file() { # _lock_file <file> <locked-file>
  age -e -i <(printf '%s\n' "${BACKUP_KEY}") -o "$2" "$1"
}

_unlock_file() { # _unlock_file <locked-file> <file>
  [ -n "${BACKUP_KEY:-}" ] || die "$(basename "$1") is locked. Put its BACKUP_KEY in .env"
  age -d -i <(printf '%s\n' "${BACKUP_KEY}") -o "$2" "$1" \
    || die "BACKUP_KEY in .env does not open $(basename "$1"). Use the one from when it was made"
}

_outside_path() { # base-20270131-023000.7301.tar.gz goes into the folder base
  echo "${OUTSIDE}/${1%%-[0-9]*}/$1.age"
}

_send_locked() { # _send_locked <file> <name outside>
  local locked rc=0; locked="$(mktemp "${BACKUP_DIR}/.sending.XXXXXX")"
  if ! _lock_file "$1" "${locked}"; then
    warn "could not lock $2 with BACKUP_KEY; it was not sent"; rc=1
  elif ! rclone copyto --retries 3 "${locked}" "$(_outside_path "$2")"; then
    warn "could not send $2 to ${CLOUDFLARE_BACKUP_BUCKET}; it is still on this server"; rc=1
  fi
  rm -f "${locked}"
  return "${rc}"
}

send_outside() { # send_outside <file>
  may_send || return 1
  local name src="$1" rc=0; name="$(basename "$1")"
  case "${name}" in
    *.sql)
      src="$(mktemp "${BACKUP_DIR}/.packed.XXXXXX")"
      gzip -c "$1" > "${src}" || { warn "could not pack ${name}; it was not sent"; rm -f "${src}"; return 1; }
      name="${name}.gz" ;;
  esac
  _send_locked "${src}" "${name}" || rc=1
  [ "${src}" = "$1" ] || rm -f "${src}"
  [ "${rc}" = "0" ] || return 1
  log "sent outside, locked -> $(_outside_path "${name}")"
  case "${name}" in base-*) note_done outside-base ;; *) note_done outside ;; esac # a restore needs the base
}

send_settings_outside() { # without them a rebuilt server would sign everybody out
  may_send || return 0
  local packed rc=0; packed="$(mktemp "${BACKUP_DIR}/.packed.XXXXXX")"
  # shellcheck disable=SC2046
  if ! tar -C "${PROJECT_DIR}" -cf - $(cd "${PROJECT_DIR}" && ls .env .deploy.env 2>/dev/null) > "${packed}"; then
    warn "could not pack the settings; they were not sent"; rc=1
  elif _send_locked "${packed}" "settings-$(_stamp).tar"; then note_done outside-settings; else rc=1; fi
  rm -f "${packed}"
  return "${rc}"
}

_hand_over_log() { # the piece being written now, instead of waiting until it is full or old enough
  local segment i
  segment="$(_ask_db "$DC" postgres 'SELECT pg_walfile_name(pg_switch_wal())' 2>/dev/null || true)"
  for i in $(seq 1 20); do
    [ -n "${segment}" ] || return 1 # it did not answer
    [ ! -f "${PG_LOG_DIR:-}/${segment}.gz" ] || return 0
    sleep 1
  done
  warn "the database has not handed over ${segment} of its log"
  return 1
}

send_log_outside() { # every few minutes: what the database wrote since the last time
  [ -d "${PG_LOG_DIR:-}" ] || return 0
  local sent waiting packed id whole=1; sent="${PG_LOG_DIR}/.sent"
  touch "${sent}"
  id="$(_database_id)" || { warn "the database does not answer and never did, so its log has no name"; return 1; }
  if _hand_over_log; then note_done log; else whole=0; fi
  [ -n "${CLOUDFLARE_BACKUP_BUCKET:-}" ] || return 0
  waiting="$(cd "${PG_LOG_DIR}" && ls -1 | grep '\.gz$' | grep -vxFf "${sent}" || true)"
  if [ -z "${waiting}" ]; then # all of it is outside, if the database handed over all of it
    [ "${whole}" = "0" ] || note_done outside-log
    return 0
  fi
  may_send || return 1
  packed="$(mktemp "${BACKUP_DIR}/.packed.XXXXXX")"
  if ! printf '%s\n' "${waiting}" | tar -C "${PG_LOG_DIR}" -cf - -T - > "${packed}"; then
    warn "could not pack the database's log; it was not sent"; rm -f "${packed}"; return 1
  fi
  if _send_locked "${packed}" "log-$(_stamp).${id}.tar"; then
    printf '%s\n' "${waiting}" >> "${sent}"
    [ "${whole}" = "0" ] || note_done outside-log
  fi
  rm -f "${packed}"
}

expire_outside() { # the same number of days as here, and never the newest three of a kind
  may_send || return 0
  local limit names kind name day
  limit="$(date -u -d "-${DB_BACKUP_RETENTION} days" +%Y%m%d%H%M%S)"
  names="$(rclone lsf --files-only -R "${OUTSIDE}")" || { warn "could not list ${CLOUDFLARE_BACKUP_BUCKET}"; return 0; }
  for kind in daily pre-migrate base settings log; do
    if [ "${kind}" = "log" ]; then # a base is worth nothing without the log after it
      day="$(_list_outside base | sort | head -n 1)" || return 0
      day="${day#base/base-}"; day="${day%%.*}"; day="${day/-/}"
      [ -z "${day}" ] || [ "${day}" -ge "${limit}" ] || limit="${day}"
    fi
    for name in $(printf '%s\n' "${names}" | { grep -E "^${kind}/${kind}-[0-9]{8}-[0-9]{6}\..*\.age$" || true; } | sort | head -n -3); do
      day="${name#"${kind}/${kind}"-}"; day="${day%%.*}"; day="${day/-/}"
      [ "${day}" -lt "${limit}" ] || continue
      rclone deletefile "${OUTSIDE}/${name}" \
        || { warn "could not delete ${name} outside. Give the place a rule that deletes after ${DB_BACKUP_RETENTION} days"; return 0; }
    done
  done
}

# --- connecting a server to the bucket --------------------------------------------------
# Takes what .env says, proves that this server can write, list, read and unlock there, and
# makes the first backup. The only thing it writes is BACKUP_KEY, when there is none yet.
connect_backups() {
  local missing key work
  is_external_db && die "DATABASE_URL names a database this script does not back up; back it up where it lives"
  # shellcheck disable=SC2086
  missing="$(_missing ${BUCKET_SETTINGS})"
  [ -z "${missing}" ] || die "fill in these lines in .env first: ${missing} (docs/ops/database.md)"
  use_bucket || die "age and rclone are needed for this"
  if [ -z "${BACKUP_KEY:-}" ]; then
    key="$(age-keygen 2>/dev/null | grep '^AGE-SECRET-KEY-')" || die "could not make BACKUP_KEY"
    upsert_env_var BACKUP_KEY "${key}"; export BACKUP_KEY="${key}"
    log "made BACKUP_KEY and saved it in .env"
  fi

  log "trying the bucket with a locked copy of the settings"
  mkdir -p "${BACKUP_DIR}" && chmod 700 "${BACKUP_DIR}"
  _take_bucket && send_settings_outside || die "the bucket did not take it. Look at the CLOUDFLARE_BACKUP_ lines in .env"
  work="$(mktemp -d "${BACKUP_DIR}/.packed.XXXXXX")"
  # shellcheck disable=SC2064
  trap "rm -rf '${work}'" EXIT
  _fetch_settings "${work}" || die "it could be written and not read back. In Cloudflare the key needs Object Read & Write"
  cmp -s "${work}/.env" "${PROJECT_DIR}/.env" || die "what came back is not what was sent"

  log "the bucket works. Now the first full backup"
  nightly_backup "$DC" || die "the bucket works, and the first backup did not finish. Run it again: ./deploy.sh --backup-db"
  log "done. From now on a backup leaves this server every night, and what was written since every 5 minutes"
  log "LAST STEP: keep a copy of the five lines this shows on another computer: grep BACKUP_ .env"
  log "Without BACKUP_KEY nobody can open these backups once this server is gone."
}

_fetch_settings() { # _fetch_settings <folder> ; the newest .env that left a server, unlocked
  local newest; newest="$(rclone lsf --files-only "${OUTSIDE}/settings" | sort | tail -n 1 || true)"
  [ -n "${newest}" ] && rclone copyto "${OUTSIDE}/settings/${newest}" "$1/settings.age" || return 1
  _unlock_file "$1/settings.age" "$1/settings.tar"
  tar -C "$1" -xf - < "$1/settings.tar"
}

# A new server starts with five lines in .env: the bucket's four and BACKUP_KEY. The rest of
# the lost server's settings are in the bucket. The five stay as typed: they may be newer.
bring_settings_back() {
  local missing work name
  # shellcheck disable=SC2086
  missing="$(_missing ${BUCKET_SETTINGS} BACKUP_KEY)"
  [ -z "${missing}" ] || die "a new server needs these lines in .env first: ${missing} (docs/ops/bad-day.md)"
  use_bucket || die "age and rclone are needed for this"
  log "bringing the settings of the lost server back"
  work="$(umask 077; mktemp -d)"
  # shellcheck disable=SC2064
  trap "rm -rf '${work}'" EXIT
  _fetch_settings "${work}" || die "there are no settings in ${CLOUDFLARE_BACKUP_BUCKET}, or the key may not read them"
  install -m 600 "${work}/.env" .env
  [ ! -f "${work}/.deploy.env" ] || install -m 600 "${work}/.deploy.env" .deploy.env
  for name in ${BUCKET_SETTINGS} BACKUP_KEY; do upsert_env_var "${name}" "${!name}"; done
  rm -rf "${work}"
}

# --- proving that a backup can be restored ----------------------------------------------
_cleanup_restore_scratch() {
  local dc="$1" db_user="$2" scratch="$3"
  $dc exec -T db psql -U "${db_user}" -d postgres -c "DROP DATABASE IF EXISTS ${scratch} WITH (FORCE);" >/dev/null 2>&1 || true
}

compare_restored() { # compare_restored <dc-cmd> <database> <check-folder> ; says every difference
  local got rc=0; got="$(mktemp -d)"
  _describe_db "$1" "$2" shape "${got}/shape" && _describe_db "$1" "$2" counts "${got}/counts" || rc=1
  if ! diff "$3/shape" "${got}/shape" > "${got}/diff"; then
    warn "the restored copy is not built like the database:"; head -n 20 "${got}/diff" >&2; rc=1
  fi
  awk 'FILENAME == ARGV[1] {a[$1] = $2; next} FILENAME == ARGV[2] {b[$1] = $2; next} {
         low = a[$1] < b[$1] ? a[$1] : b[$1]; high = a[$1] < b[$1] ? b[$1] : a[$1]; seen++
         if (!($1 in a) || $2 + 0 < low + 0 || $2 + 0 > high + 0) {
           print $1 ": " $2 " rows restored, " a[$1] " to " b[$1] " expected"; bad = 1 } }
       END { if (!seen) { print "no tables were restored"; bad = 1 } exit bad }' \
    "$3/before" "$3/after" "${got}/counts" >&2 || rc=1
  rm -rf "${got}"
  return "${rc}"
}

restore_test_bundled_db() { # restore_test_bundled_db <dc-cmd>
  local dc="$1" latest db_user scratch mem_cnt mig_cnt usr_cnt proj_cnt row_cnt check rc=0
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
    # An extension may keep memories in tables of its own: "memories=0" alone would read like a loss.
    row_cnt="$(_ask_db "${dc}" "${scratch}" "${COUNT_SQL}" | awk '{all += $NF} END {print all}' || true)"
    check="${latest%.sql}.check"
    if [ -d "${check}" ]; then # a dump made by hand has none, and is only counted
      compare_restored "${dc}" "${scratch}" "${check}" || rc=1
    fi
    case "${mem_cnt}:${mig_cnt}:${usr_cnt}:${proj_cnt}:${row_cnt}" in
      *[!0-9:]*|:*|*:|*::*) rc=1 ;;
      *)
        if [ "${mig_cnt}" -lt 1 ]; then rc=1; fi
        if [ "$rc" -eq 0 ]; then
          log "restore-test PASSED: memories=${mem_cnt}, migrations=${mig_cnt}, users=${usr_cnt}, projects=${proj_cnt}, rows in all=${row_cnt} (from $(basename "${latest}"))"
          note_done restore-test
        fi
        ;;
    esac
  fi
  $dc exec -T db psql -U "${db_user}" -d postgres -c "DROP DATABASE IF EXISTS ${scratch} WITH (FORCE);" >/dev/null 2>&1 || true
  trap - RETURN EXIT INT TERM
  [ "$rc" -eq 0 ] || die "restore-test failed for ${latest}"
}

nightly_backup() { # nightly_backup <dc-cmd> ; one failing part does not stop the others
  local rc=0
  # What a killed run left behind; some of it was never locked.
  find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name '*.tmp' -o -name '*.tmp.err' -o -name '.packed.*' -o -name '.sending.*' \) \
    -mmin +720 -delete 2>/dev/null || true
  rm -rf "${BACKUP_DIR}"/.proving.*
  (backup_bundled_db "$1" daily strict) || rc=1
  backup_base "$1" || rc=1
  send_settings_outside || true # said already, and noticed by the look at the server
  expire_outside
  (restore_test_bundled_db "$1") || rc=1
  if [ -n "${CLOUDFLARE_BACKUP_BUCKET:-}" ] && [ -z "$(find "${STATE_DIR}/done-outside-proof" -mtime -6 2>/dev/null)" ]; then
    (prove_outside) || rc=1 # once a week
  fi
  return "${rc}"
}

install_backup_cron() {
  cat > "${BACKUP_CRON_FILE}" <<EOF
# Backups of the bundled Postgres (host local time). Managed by deploy.sh.
30 2 * * * root bash ${PROJECT_DIR}/deploy.sh --backup-db >/dev/null 2>&1 || logger -t ${SITE_NAME}-cron "nightly backup or its restore test failed"
*/5 * * * * root bash ${PROJECT_DIR}/deploy.sh --send-log >/dev/null 2>&1 || logger -t ${SITE_NAME}-cron "sending the database log failed"
EOF
  chmod 644 "${BACKUP_CRON_FILE}" 2>/dev/null || true
}

# --- bringing the database back ----------------------------------------------------------
# Always into a new volume. The old one is never written to, so a restore that turns out
# wrong is undone by naming the old volume in .env again.
_unlock_into() { # _unlock_into <file> <folder> ; copies, unlocking what is locked
  case "$1" in
    *.age) _unlock_file "$1" "$2/$(basename "${1%.age}")" ;;
    *) cp "$1" "$2/" ;;
  esac
}

_on_volume() { # _on_volume <volume> ; starts the database on it. .env still names the one before
  export DB_VOLUME="$1" PG_LOG_COPY=on PG_LOG_SECONDS="${BACKUP_LOG_SECONDS}" PG_LOG_DIR
  PG_LOG_DIR="$(cd "${BACKUP_DIR}/log" && mkdir -p "$1" && cd "$1" && pwd)"
  chown 999:999 "${PG_LOG_DIR}"
  $DC up -d db </dev/null
}

_start_app() { # the release that was live, when there was one
  load_slot_state
  [ -n "$(slot_image "${ACTIVE_SLOT:-blue}")" ] || return 1
  $DC up -d --no-deps "$(slot_service "${ACTIVE_SLOT}")" compactor </dev/null
  wait_slot_ready "${ACTIVE_SLOT}" || die "the app does not answer; look at: $DC logs $(slot_service "${ACTIVE_SLOT}")"
}

# Every restore begins a new line of the log at the moment it is done, and the old line keeps
# what was written before. So a minute belongs to the last line begun before it; without
# this, going back twice would follow the first restore and silently miss what it left out.
_line_of() { # _line_of <log folder> <time>
  local file begun until line="current"; until="$(date -u -d "$2" +%s)"
  for file in $(ls -1 "$1" | { grep -E '^[0-9A-F]{8}\.history\.gz$' || true; } | sort); do
    begun="$(od -An -tu4 -j4 -N4 "$1/${file}" | tr -d ' ')" # gzip keeps the time of the file it packed
    [ "${begun:-0}" -le "${until}" ] && line="0x${file%%.*}"
  done
  echo "${line}"
}

_wait_restored() { # until the database has replayed its log and takes writes again
  local i state
  for i in $(seq 1 1800); do # an hour: a long log takes its time, and a dead end is noticed
    [ "$(_ask_db "$DC" postgres 'SELECT pg_is_in_recovery()' 2>/dev/null || true)" = "f" ] && return 0
    state="$($DC ps -a db --format '{{.State}}')" # before its log, so a crash seen here is explained there
    if [[ "$($DC logs --tail=60 db 2>&1)" == *"recovery ended before configured recovery target"* ]]; then
      warn "the log that was found ends before ${RESTORE_UNTIL}. Without --until you get the last state it holds"
      return 1
    fi
    [ "${state}" != "restarting" ] || { $DC logs --tail=20 db >&2; return 1; }
    sleep 2
  done
  return 1
}

# Finds the full backup to begin with and the log after it, and puts both, unlocked, into
# <work>/in and <work>/log. Sets BASE to the name of the full backup.
_gather() { # _gather <folder or outside> <work folder>
  local from="$1" work="$2" names until_stamp file stamp numbers
  mkdir -p "${work}/in" "${work}/log" "${work}/outside"
  if [ "${from}" = "outside" ]; then
    outside_is_set || die "the backups outside cannot be reached: see the CLOUDFLARE_BACKUP_ lines and BACKUP_KEY in .env"
    names="$(_list_outside base && _list_outside log)" || die "could not list what is in ${CLOUDFLARE_BACKUP_BUCKET}"
    names="$(printf '%s\n' "${names}" | sed 's|.*/||')"
  else
    [ -d "${from}" ] || die "there is no folder ${from}"
    names="$(ls -1 "${from}")"
  fi

  until_stamp="99999999-999999"
  [ -z "${RESTORE_UNTIL}" ] || until_stamp="$(date -u -d "${RESTORE_UNTIL}" +%Y%m%d-%H%M%S)" || die "cannot read the time '${RESTORE_UNTIL}'"
  names="$(printf '%s\n' "${names}" | { grep -E "^(base|log)-[0-9]{8}-[0-9]{6}\.${RESTORE_DATABASE:-[0-9]+}\.tar(\.gz)?(\.age)?$" || true; } | sort)"
  numbers="$(printf '%s\n' "${names}" | sed -n 's/^base-[0-9-]*\.\([0-9]*\)\..*/\1/p' | sort -u)"
  if [ "$(printf '%s\n' "${numbers}" | grep -c .)" -gt 1 ]; then
    warn "there are backups of more than one database here:"
    for file in ${numbers}; do
      warn "  ${file}, last copied $(printf '%s\n' "${names}" | sed -n "s/^base-\([0-9-]*\)\.${file}\..*/\1/p" | tail -n 1) (UTC)"
    done
    die "say which one: --database <its number>"
  fi
  BASE=""
  for file in $(printf '%s\n' "${names}" | grep '^base-' || true); do
    stamp="${file#base-}"; [[ "${stamp%%.*}" < "${until_stamp}" ]] && BASE="${file}"
  done
  [ -n "${BASE}" ] || die "there is no full backup${RESTORE_UNTIL:+ from before ${RESTORE_UNTIL}} in ${from}"

  # Only the log sent since that backup: it holds all that is needed, and nothing of a restore
  # that was undone before it.
  stamp="${BASE#base-}"; stamp="${stamp%%.*}"
  names="$(printf '%s\n' "${names}" | awk -v since="log-${stamp}" '/^log-/ && substr($0, 1, length(since)) >= since')"
  if [ "${from}" = "outside" ]; then
    log "downloading from ${CLOUDFLARE_BACKUP_BUCKET}"
    printf '%s\n' "base/${BASE}" ${names:+$(printf 'log/%s\n' ${names})} > "${work}/wanted"
    rclone copy --files-from "${work}/wanted" "${OUTSIDE}" "${work}/outside" || die "could not download the backups"
    from="${work}/outside"
    find "${from}" -mindepth 2 -type f -exec mv -t "${from}" {} +
  fi
  _unlock_into "${from}/${BASE}" "${work}/in"
  for file in ${names}; do
    _unlock_into "${from}/${file}" "${work}/in"
    tar -C "${work}/log" -xf "${work}/in/${file%.age}" || die "${file} is damaged. Without --until nothing after it can come back; name a minute before it"
    rm -f "${work}/in/${file%.age}"
  done
}

_unpack_base() { # _unpack_base <work folder> <volume> <log folder> <how Postgres recovers>
  local need free
  need="$(gunzip -c "$1/in/${BASE%.age}" | wc -c)" || die "${BASE} is damaged"
  free="$(df -PB1 "$(docker info --format '{{.DockerRootDir}}')" | awk 'NR == 2 {print $4}')"
  [ "${free}" -gt "$((need + 536870912))" ] \
    || die "the database needs $((need / 1048576 + 512)) MB and there are $((free / 1048576)) MB free. Nothing was changed"
  DB_VOLUME="$2" PG_LOG_DIR="$3" $DC run --rm --no-deps -T -e RECOVER="$4" --entrypoint bash db -c 'set -e; cd /var/lib/postgresql/data; tar -xzf -
      printf "%s\n" "$RECOVER" >> postgresql.auto.conf; touch recovery.signal
      chown -R postgres:postgres .; chmod 700 .' \
    < "$1/in/${BASE%.age}" || return 1
}

READ_LOG="restore_command = 'gunzip -c /var/backups/log/%f.gz > %p'"

# Everything a lost server would need, tried for real: what is outside is downloaded, unlocked
# and started as a database of its own, which is then compared with this one and thrown away.
prove_outside() {
  outside_is_set || return 1
  local work volume box rc=1 there here i
  RESTORE_FROM=outside; RESTORE_UNTIL=""; RESTORE_DATABASE="$(_database_id)" || return 1
  work="$(mktemp -d "${BACKUP_DIR}/.proving.XXXXXX")"; volume="${SITE_NAME}_proof"; box="${SITE_NAME}-proof"
  # shellcheck disable=SC2064
  trap "docker rm -f '${box}' >/dev/null 2>&1; docker volume rm '${volume}' >/dev/null 2>&1; rm -rf '${work}'" EXIT
  docker rm -f "${box}" >/dev/null 2>&1 || true; docker volume rm "${volume}" >/dev/null 2>&1 || true
  _gather outside "${work}"
  chown -R 999:999 "${work}/log"; chmod 711 "${work}"
  _unpack_base "${work}" "${volume}" "${work}/log" "${READ_LOG}" || die "could not unpack ${BASE}"
  DB_VOLUME="${volume}" PG_LOG_DIR="${work}/log" PG_LOG_COPY=off $DC run -d --no-deps --name "${box}" db </dev/null >/dev/null
  for i in $(seq 1 600); do
    there="$(docker exec "${box}" psql -U "${DB_USER:-mayinsa}" -d "${DB_NAME:-mayinsa}" -tAc \
      "SELECT pg_is_in_recovery() || ' ' || (SELECT count(*) FROM fg_memories) || ' ' || (SELECT count(*) FROM fg_users)" 2>/dev/null </dev/null || true)"
    [[ "${there}" != "false "* ]] || { rc=0; break; }
    [ -n "$(docker ps -q --filter "name=^${box}$")" ] || break
    sleep 2
  done
  [ "${rc}" = "0" ] || { docker logs --tail 20 "${box}" >&2 || true; die "the copy outside did not come back as a database"; }
  here="$(_ask_db "$DC" "${DB_NAME:-mayinsa}" "SELECT (SELECT count(*) FROM fg_memories) || ' ' || (SELECT count(*) FROM fg_users)")"
  log "the copy outside comes back: ${there#false } memories and accounts, and ${here} here"
  awk -v t="${there#false }" -v h="${here}" 'BEGIN { split(t, a, " "); split(h, b, " ")
      exit !(a[1] >= b[1] * 0.9 - 50 && a[2] >= b[2] * 0.9 - 5) }' || die "that is too few"
  note_done outside-proof
}

restore_database() {
  local before had_before=0 work volume logs recover i
  is_external_db && die "DATABASE_URL names a database this script does not run; restore it where it lives"
  mkdir -p "${BACKUP_DIR}/log" "${STATE_DIR}" && chmod 700 "${BACKUP_DIR}" "${BACKUP_DIR}/log"
  # A connection that drops must not stop this halfway. What it says is kept as well.
  trap '' HUP
  exec > >(tee --output-error=warn -a "${BACKUP_DIR}/restore.log") 2>&1
  log "this goes on if your connection drops; what it says is also in ${BACKUP_DIR}/restore.log"
  rm -rf "${BACKUP_DIR}"/restoring.* # what one that was cut off left, unlocked files included
  work="$(mktemp -d "${BACKUP_DIR}/restoring.XXXXXX")"
  # shellcheck disable=SC2064
  trap "rm -rf '${work}'" EXIT
  _hand_over_log || true # what a database that still runs here has not copied out yet
  _gather "${RESTORE_FROM}" "${work}"
  log "restoring ${BASE} and what was written after it"
  # On the server itself the log lies beside the bases, by volume.
  if [ -d "${RESTORE_FROM}/log" ]; then cp -n "${RESTORE_FROM}/log/${DB_VOLUME:-mayinsa_pgdata}"/*.gz "${work}/log/" 2>/dev/null || true; fi

  volume="${SITE_NAME}_pgdata_$(date -u +%Y%m%d%H%M%S)"
  logs="$(cd "${BACKUP_DIR}/log" && pwd)/${volume}"
  mkdir -p "${logs}"; cp "${work}/log/"*.gz "${logs}/" 2>/dev/null || warn "no log was found: this is the state of the base alone"
  chown -R 999:999 "${logs}"
  recover="${READ_LOG}"
  [ -z "${RESTORE_UNTIL}" ] || recover="${recover}
recovery_target_time = '$(date -u -d "${RESTORE_UNTIL}" '+%Y-%m-%d %H:%M:%S+00')'
recovery_target_action = 'promote'
recovery_target_timeline = '$(_line_of "${logs}" "${RESTORE_UNTIL}")'"
  if ! (_unpack_base "${work}" "${volume}" "${logs}" "${recover}"); then
    docker volume rm "${volume}" >/dev/null 2>&1 || true; rm -rf "${logs}"
    die "the database's files were not unpacked, so nothing was changed"
  fi

  before="${DB_VOLUME:-mayinsa_pgdata}"
  ! docker volume inspect "${before}" >/dev/null 2>&1 || had_before=1
  [ "${had_before}" = "0" ] || log "the database from before stays on ${before}, as it is"
  log "starting the database on ${volume}"
  touch "${RESTORE_MARK}"
  $DC stop app app-green compactor >/dev/null 2>&1 || true
  _on_volume "${volume}"
  if ! _wait_restored; then
    if [ "${had_before}" = "1" ]; then warn "putting the database from before back"; _on_volume "${before}"; else $DC rm -sf db >/dev/null 2>&1 || true; fi
    docker volume rm "${volume}" >/dev/null 2>&1 && rm -rf "${logs}"
    rm -f "${RESTORE_MARK}"
    [ "${had_before}" = "1" ] || die "the database could not be restored"
    _start_app || true
    die "nothing was restored. The database is the one from before."
  fi
  for i in restore_command recovery_target_time recovery_target_action recovery_target_timeline; do
    _ask_db "$DC" postgres "ALTER SYSTEM RESET ${i}" >/dev/null
  done
  # A new server may have a password of its own.
  printf "ALTER ROLE \"%s\" PASSWORD '%s';\n" "${DB_USER:-mayinsa}" "${DB_PASSWORD:-mayinsa}" \
    | $DC exec -T db psql -U "${DB_USER:-mayinsa}" -d postgres -v ON_ERROR_STOP=1 >/dev/null
  # Only now is it the database: one that was cut off before leaves .env as it was.
  upsert_env_var DB_VOLUME "${volume}"; ensure_log_copy
  rm -f "${RESTORE_MARK}"
  log "restored. The newest memory is from $(_ask_db "$DC" "${DB_NAME:-mayinsa}" 'SELECT max(created_at) FROM fg_memories')"
  if _start_app; then log "the app is up on the restored database"; else log "Now run ./deploy.sh to start the app."; fi
  backup_base "$DC" || true # the place to start from for whatever goes wrong next
}

# A new server that was given the settings of a lost one would otherwise begin with an empty
# database, and nobody would notice until people miss what they saved.
refuse_to_begin_empty() {
  is_external_db && return 0
  ! docker volume inspect "${DB_VOLUME:-mayinsa_pgdata}" >/dev/null 2>&1 && [ -n "${CLOUDFLARE_BACKUP_BUCKET:-}" ] || return 0
  outside_is_set || die "look at the CLOUDFLARE_BACKUP_ lines in .env, or empty them to begin without backups outside"
  local held; held="$(_list_outside base)" || die "${CLOUDFLARE_BACKUP_BUCKET} cannot be read, so nobody can say if your database is in there. Look at the CLOUDFLARE_BACKUP_ lines in .env"
  [ -z "${held}" ] || die "this server has no database yet, and ${CLOUDFLARE_BACKUP_BUCKET} holds backups of one. Bring it back first: ./deploy.sh --restore outside. To begin with an empty one, name another bucket in .env"
}
