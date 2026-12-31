# shellcheck shell=bash
# Releases: the image, the two slots, switching between them, and the way back.
# Sourced by deploy.sh.
#
# The app has two slots, blue (`app`) and green (`app-green`). nginx sends everything to
# one of them. A new release starts in the other, is checked there, and only then gets
# the traffic, so nobody meets a server that is starting up or broken. The old slot keeps
# running for a while, which makes going back a matter of seconds.
#
# Where this script never set up nginx (a local domain, or --no-edge from the start) there
# is nothing to switch: the app is replaced in place, and put back if the new one fails
# its checks.

RELEASE_IMAGE="${RELEASE_IMAGE:-}"                  # registry/name to download from; empty builds here
RELEASES_KEPT="${RELEASES_KEPT:-3}"                 # earlier releases kept to go back to
RETIRE_AFTER_SECONDS="${RETIRE_AFTER_SECONDS:-600}"
GREEN_PORT="${GREEN_PORT:-8081}"
UPSTREAM_CONF="${UPSTREAM_CONF:-/etc/nginx/${SITE_NAME}-upstream.conf}"
SLOT_STATE="${SLOT_STATE:-${STATE_DIR}/slot.env}"
RELEASE_HISTORY="${RELEASE_HISTORY:-${STATE_DIR}/releases}"   # images that went live, newest last
ONE_WAY_NOTE="${ONE_WAY_NOTE:-${STATE_DIR}/one-way}"

ACTIVE_SLOT=""
SAVED_SLOT=""
RETIRE_AT=""
NEW_IMAGE=""

# --- what is running ----------------------------------------------------------
_edge_slot() { # the slot nginx was last pointed at
  local port; port="$(sed -n 's/^ *server 127\.0\.0\.1:\([0-9]*\);$/\1/p' "${UPSTREAM_CONF}" 2>/dev/null || true)"
  if [ "${port}" = "${GREEN_PORT}" ]; then echo green; elif [ "${port}" = "${PORT:-8080}" ]; then echo blue; fi
}

load_slot_state() { # what nginx uses is live, whatever a deploy that was cut off wrote down
  ACTIVE_SLOT=""; RETIRE_AT=""
  load_env_file "${SLOT_STATE}"
  export GREEN_PORT
  SAVED_SLOT="${ACTIVE_SLOT}"
  local edge; edge="$(_edge_slot)"
  if [ -n "${ACTIVE_SLOT}" ] && [ -n "${edge}" ]; then ACTIVE_SLOT="${edge}"; fi
}

finish_cut_switch() { # only under the deploy lock: a deploy that is still running does this itself
  [ "${ACTIVE_SLOT}" != "${SAVED_SLOT}" ] || return 0
  local live="${ACTIVE_SLOT}"
  warn "the last deploy was cut off after its switch: the ${live} slot is live"
  ACTIVE_SLOT="${SAVED_SLOT}"
  go_live "${live}" "$(slot_image "${live}")"
  record_release "$(slot_image "${live}")"
}

save_slot_state() {
  local tmp; mkdir -p "${STATE_DIR}"; tmp="$(mktemp "${SLOT_STATE}.XXXXXX")"
  printf '%s\n' "ACTIVE_SLOT=${ACTIVE_SLOT}" "RETIRE_AT=${RETIRE_AT}" \
    "IMAGE_BLUE=${IMAGE_BLUE:-}" "IMAGE_GREEN=${IMAGE_GREEN:-}" \
    "IMAGE_WORKER=${IMAGE_WORKER:-}" > "${tmp}"
  mv "${tmp}" "${SLOT_STATE}"
}

slot_service() { [ "$1" = "green" ] && echo "app-green" || echo "app"; }
slot_port()    { [ "$1" = "green" ] && echo "${GREEN_PORT}" || echo "${PORT:-8080}"; }
other_slot()   { [ "$1" = "blue" ] && echo "green" || echo "blue"; }
slot_image()   { [ "$1" = "green" ] && echo "${IMAGE_GREEN:-}" || echo "${IMAGE_BLUE:-}"; }
set_slot_image() {
  if [ "$1" = "green" ]; then export IMAGE_GREEN="$2"; else export IMAGE_BLUE="$2"; fi
}
slot_container() { $DC ps -q "$(slot_service "$1")" 2>/dev/null | head -n 1; }

uses_slots() { # --no-edge leaves nginx's setup alone; a server that has it still switches
  is_local_domain "${DOMAIN:-localhost}" && return 1
  [ "${SKIP_EDGE}" != "1" ] || [ -f "${UPSTREAM_CONF}" ]
}

release_name() { # the commit, or a name of its own when what is deployed is not that commit
  local sha; sha="$(git rev-parse HEAD 2>/dev/null || true)"
  if [ -n "${sha}" ] && [ -z "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    echo "${sha}"
  else
    echo "local-$(date -u +%Y%m%d%H%M%S)"
  fi
}

# --- the image -----------------------------------------------------------------
obtain_image() { # sets NEW_IMAGE; downloads it, or builds it here when RELEASE_IMAGE is empty
  local name; name="$(release_name)"
  if [ -n "${RELEASE_IMAGE}" ]; then
    NEW_IMAGE="${RELEASE_IMAGE}:${name}"
    log "downloading ${NEW_IMAGE}"
    retry 3 10 -- docker pull -q "${NEW_IMAGE}" >/dev/null \
      || die "could not download ${NEW_IMAGE}. Did its checks pass, and is this server signed in to ${RELEASE_IMAGE%%/*}? Nothing was changed."
    [ "$(docker inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "${NEW_IMAGE}")" = "${name}" ] \
      || die "${NEW_IMAGE} was not built from that commit. Nothing was changed."
    return 0
  fi
  NEW_IMAGE="${SITE_NAME}:${name}"
  assert_build_memory
  export COMPOSE_BAKE=false
  local flags=""
  [ "${NO_CACHE}" = "yes" ] && flags="--no-cache --pull"
  log "building ${NEW_IMAGE} (embeddings=${WITH_EMBEDDINGS})"
  # shellcheck disable=SC2086
  IMAGE_BLUE="${NEW_IMAGE}" $DC build ${flags} --build-arg WITH_EMBEDDINGS="${WITH_EMBEDDINGS}" \
    --build-arg RELEASE="${name}" app
}

# --- checks ----------------------------------------------------------------------
_http_status() { curl -s -o /dev/null -w '%{http_code}' --max-time 10 "$@" 2>/dev/null || true; }

slot_ready() { # slot_ready <slot> : it reaches its database and runs the release we put there
  local url; url="http://127.0.0.1:$(slot_port "$1")"
  local body status
  body="$(curl -s --max-time 5 -w '\n%{http_code}' "${url}/ready" 2>/dev/null || true)"
  status="${body##*$'\n'}"
  case "${status}" in
    200) printf '%s' "${body}" | grep -qF "\"${2:-$(slot_image "$1" | sed 's/.*://')}\"" ;;
    *) return 1 ;;
  esac
}

wait_slot_ready() {
  local i
  for i in $(seq 1 "${HEALTH_RETRIES}"); do
    slot_ready "$1" && return 0
    sleep 2
  done
  return 1
}

MADE_UP_KEY="mayinsa_ak_made-up-by-the-deploy-to-see-it-refused"

# Real requests, reading only: the pages answer, a stranger is refused, and a signed-in
# caller gets an answer that came out of the database.
smoke_test() { # smoke_test <slot>
  local url status answer; url="http://127.0.0.1:$(slot_port "$1")"
  status="$(_http_status "${url}/login")"
  [ "${status}" = "200" ] || { warn "check failed: /login answered ${status}"; return 1; }
  # As nginx passes a visitor on: what only fails behind it should fail here, not there.
  curl -fsS --max-time 10 -H "Host: ${DOMAIN:-localhost}" -H 'X-Forwarded-For: 127.0.0.1' \
    -H 'X-Forwarded-Proto: https' "${url}/health" 2>/dev/null | grep -qF '"ok"' \
    || { warn "check failed: visitors would not get an answer"; return 1; }
  [ -n "${API_TOKEN:-}" ] || return 0
  status="$(_http_status "${url}/v1/projects")"
  [ "${status}" = "401" ] || { warn "check failed: a stranger was answered ${status} instead of 401"; return 1; }
  if is_truthy "${HOSTED:-false}"; then
    # Nothing here opens a locked account, the server's own token included, and trying it would
    # tell its person that an app lost its connection. A key nobody has is looked up all the same:
    # it is refused only by an app that can read its database.
    status="$(_http_status -H "Authorization: Bearer ${MADE_UP_KEY}" -H 'Content-Type: application/json' \
      -H 'Accept: application/json, text/event-stream' \
      -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' "${url}/mcp/")"
    [ "${status}" = "401" ] || { warn "check failed: a made-up key was answered ${status} instead of 401"; return 1; }
    return 0
  fi
  # The token goes in on standard input, never where a process list would show it.
  answer="$(printf 'Authorization: Bearer %s\n' "${API_TOKEN}" | curl -s --max-time 20 -H @- \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list","arguments":{}}}' \
    "${url}/mcp/" 2>/dev/null || true)"
  if [[ "${answer}" != *'"result"'* || "${answer}" == *'"isError":true'* ]]; then
    warn "check failed: a signed-in app got no answer from memory"
    return 1
  fi
}

edge_answers() { # through nginx, as a visitor would come in
  local d="${DOMAIN:-localhost}"
  curl -fsSk --max-time 10 --resolve "${d}:443:127.0.0.1" "https://${d}/health" 2>/dev/null | grep -qF '"ok"' \
    || curl -fsS --max-time 10 --resolve "${d}:80:127.0.0.1" "http://${d}/health" 2>/dev/null | grep -qF '"ok"' \
    || curl -fsS --max-time 10 "https://${d}/health" 2>/dev/null | grep -qF '"ok"'
}

# --- starting, switching, stopping -----------------------------------------------
full_workers() { echo "${UVICORN_WORKERS:-1}"; }

start_workers() { # on a small server a second copy starts with one process (retire_old_slot adds the rest)
  local total; total="$(awk '/MemTotal/ {print int($2/1024)}' "${MEMINFO:-/proc/meminfo}" 2>/dev/null || echo 0)"
  if uses_slots && [ -n "${ACTIVE_SLOT}" ] && [ "${total}" -gt 0 ] && [ "${total}" -lt 2000 ]; then echo 1; else full_workers; fi
}

# Every process keeps two pools of MAX_WORKERS threads, and each thread one connection. While
# a release is switched, both slots hold theirs; the rest is for backups and migrations.
check_connections() {
  is_external_db && return 0
  local most limit="${PG_MAX_CONNECTIONS:-100}"
  most=$(( ($(full_workers) + $(start_workers)) * 2 * ${MAX_WORKERS:-10} ))
  [ $(( most + 15 )) -le "${limit}" ] && return 0
  warn "the app may open ${most} database connections and the database takes ${limit}: raise PG_MAX_CONNECTIONS or lower MAX_WORKERS in .env"
}

start_slot() { # start_slot <slot> <image>
  set_slot_image "$1" "$2"
  save_slot_state
  START_WORKERS="$(start_workers)"; export START_WORKERS
  log "starting ${2} in the $1 slot"
  $DC up -d --no-deps --force-recreate "$(slot_service "$1")"
}

slot_passes() { # slot_passes <slot> ; on failure its log is shown
  if wait_slot_ready "$1" && smoke_test "$1"; then return 0; fi
  $DC logs --tail=60 "$(slot_service "$1")" >&2 || true
  return 1
}

write_upstream() { # write_upstream <slot>
  local tmp; tmp="$(mktemp "${UPSTREAM_CONF}.XXXXXX")"
  render_upstream_block "$(slot_port "$1")" > "${tmp}"; chmod 644 "${tmp}"
  mv "${tmp}" "${UPSTREAM_CONF}"
}

# A reload returns before nginx's old workers stop taking requests. Until they do, asking the
# site may ask the release before, so its good answer would say nothing about this one.
_nginx_workers() { pgrep -xf 'nginx: worker process' 2>/dev/null || true; }

point_edge_at() { # point_edge_at <slot> ; running requests finish where they started
  local before old i; before="$(cat "${UPSTREAM_CONF}" 2>/dev/null || true)"
  old="$(_nginx_workers)"
  write_upstream "$1"
  if nginx -t >/dev/null 2>&1 && systemctl reload nginx; then
    for i in $(seq 1 50); do
      [ -n "${old}" ] && _nginx_workers | grep -qxF "${old}" || return 0
      sleep 0.2
    done
    warn "nginx's old workers are still taking requests"
    return 0
  fi
  [ -z "${before}" ] || printf '%s\n' "${before}" > "${UPSTREAM_CONF}"
  return 1
}

switch_to() { # switch_to <slot> ; goes back by itself when the site stops answering
  local answered=0 good=0 bad=0
  edge_answers && answered=1
  point_edge_at "$1" || { warn "nginx refused the switch; the live release was not touched"; return 1; }
  while [ "${bad}" -lt 3 ]; do
    if edge_answers; then good=$((good + 1)); else good=0; bad=$((bad + 1)); fi
    if [ "${good}" -ge 3 ]; then log "traffic goes to the $1 slot"; return 0; fi
    sleep 1
  done
  if [ "${answered}" = "0" ]; then
    # It could not be asked before the switch either, so this says nothing about the release.
    warn "the site cannot be checked from here through nginx; check https://${DOMAIN}/health yourself"
    return 0
  fi
  [ -z "${ACTIVE_SLOT}" ] || point_edge_at "${ACTIVE_SLOT}" || true
  warn "the site stopped answering after the switch, so it was switched back"
  return 1
}

use_worker_image() { # the background worker runs the live release
  export IMAGE_WORKER="$1"
  $DC up -d --no-deps compactor || warn "the background worker did not start; the site is not affected"
  [ "${EMBEDDINGS:-off}" != "on" ] || $DC up -d --no-deps embed-worker \
    || warn "the worker for finding by meaning did not start; search goes on with words"
}

record_release() {
  mkdir -p "${STATE_DIR}"
  if [ "$(tail -n 1 "${RELEASE_HISTORY}" 2>/dev/null || true)" != "$1" ]; then
    printf '%s\n' "$1" >> "${RELEASE_HISTORY}"
  fi
}

go_live() { # go_live <slot> <image> : everything that follows a successful switch
  local previous="${ACTIVE_SLOT}"
  ACTIVE_SLOT="$1"
  RETIRE_AT=""
  if [ -n "${previous}" ] && [ "${previous}" != "$1" ]; then
    RETIRE_AT="$(( $(date +%s) + RETIRE_AFTER_SECONDS ))"
  fi
  export IMAGE_WORKER="$2"
  save_slot_state # first: what follows takes seconds, and a deploy can be cut off in any of them
  use_worker_image "$2"
}

replace_in_place() { # replace_in_place <image>
  local previous; previous="$(slot_image blue)"
  start_slot blue "$1"
  if slot_passes blue; then return 0; fi
  if [ -n "${previous}" ] && [ "${previous}" != "$1" ]; then
    warn "putting ${previous} back"
    start_slot blue "${previous}"
    wait_slot_ready blue || warn "${previous} does not answer either; look at: $DC logs app"
  fi
  return 1
}

give_up_on() { # give_up_on <slot> ; the live release goes on alone, at full strength
  $DC stop "$(slot_service "$1")" || true
  RETIRE_AT="$(date +%s)"; save_slot_state # retire_old_slot does the rest
}

deploy_release() { # puts NEW_IMAGE live, or leaves what is live as it was
  check_connections
  if ! uses_slots; then
    replace_in_place "${NEW_IMAGE}" || die "the new release failed its checks"
    ACTIVE_SLOT="blue"; go_live blue "${NEW_IMAGE}"
    record_release "${NEW_IMAGE}"
    return 0
  fi
  local target="blue"
  [ -z "${ACTIVE_SLOT}" ] || target="$(other_slot "${ACTIVE_SLOT}")"
  RETIRE_AT=""; save_slot_state # the slot we are about to reuse must not be stopped under us
  start_slot "${target}" "${NEW_IMAGE}"
  if ! slot_passes "${target}"; then
    [ -z "${ACTIVE_SLOT}" ] || give_up_on "${target}"
    die "the new release failed its checks and was stopped. The live release was not touched."
  fi
  if [ -z "${ACTIVE_SLOT}" ]; then
    provision_edge
    # nginx may have been here before and still send visitors elsewhere: this server lost what
    # it wrote down, or its first deploy was cut off.
    point_edge_at "${target}" || die "nginx refused its settings; see: nginx -t"
  elif ! switch_to "${target}"; then
    give_up_on "${target}"
    die "the new release could not take over. The one before it is live."
  fi
  go_live "${target}" "${NEW_IMAGE}"
  record_release "${NEW_IMAGE}"
}

# --- afterwards --------------------------------------------------------------------
# Docker brings the app back after a crash or a restart of the machine, but not when it takes
# it for stopped by hand. Visitors are sent to this slot, so it runs. Not after a restore was
# cut off: which database runs is then for a person to say.
start_live_slot() { # called every minute, under the deploy lock
  load_slot_state
  [ -n "${ACTIVE_SLOT}" ] || return 0
  local service; service="$(slot_service "${ACTIVE_SLOT}")"
  [ -z "$(slot_container "${ACTIVE_SLOT}")" ] && [ -n "$($DC ps -aq "${service}" 2>/dev/null)" ] || return 0
  if [ -e "${RESTORE_MARK}" ]; then
    warn "the live app stays stopped: a restore was cut off. Run it again, or run ./deploy.sh for the database from before"
    return 0
  fi
  warn "the live app was not running; starting it"
  $DC start "${service}" || warn "the live app did not start; look at: $DC logs ${service}"
}

retire_old_slot() { # called every minute; does its work once, when the time has come
  load_slot_state
  finish_cut_switch
  [ -n "${RETIRE_AT}" ] && [ "$(date +%s)" -ge "${RETIRE_AT}" ] || return 0
  local old container n
  old="$(other_slot "${ACTIVE_SLOT}")"
  log "stopping the previous release ($(slot_image "${old}"))"
  $DC stop "$(slot_service "${old}")"
  RETIRE_AT=""; save_slot_state
  container="$(slot_container "${ACTIVE_SLOT}")"
  # uvicorn adds one process for each of these signals. Sent one by one: two at once count as one.
  # From inside: after 'docker kill', whatever the signal, Docker takes the container for one
  # that was stopped by hand and does not start it again when the machine restarts.
  for n in $(seq "$(( $(docker exec "${container}" cat /tmp/workers 2>/dev/null || full_workers) + 1 ))" "$(full_workers)"); do
    docker exec "${container}" sh -c "kill -s TTIN 1 && echo ${n} > /tmp/workers"
    sleep 2
  done
  settle_one_way_steps
  forget_old_images
}

# Steps that remove something the previous release still needs wait until it is stopped.
# After one of them there is no way back past this release.
settle_one_way_steps() {
  local out; out="$($DC exec -T "$(slot_service "${ACTIVE_SLOT}")" mayinsa-migrate --post-deploy 2>&1)" \
    || { warn "a data step did not settle: ${out}"; return 0; }
  if printf '%s\n' "${out}" | grep -q '^applied .* (one way)$'; then
    slot_image "${ACTIVE_SLOT}" > "${RELEASE_HISTORY}"
    date -u +%Y-%m-%dT%H:%M:%SZ > "${ONE_WAY_NOTE}"
    log "a data step removed what earlier releases need; there is no way back past this release"
  fi
}

forget_old_images() { # only names this script gave, never anyone else's image
  local tmp name; tmp="$(mktemp)"
  tail -n "$((RELEASES_KEPT + 1))" "${RELEASE_HISTORY}" > "${tmp}" 2>/dev/null || true
  cat "${tmp}" > "${RELEASE_HISTORY}"; rm -f "${tmp}"
  for name in $(for tmp in "${SITE_NAME}" ${RELEASE_IMAGE:+"${RELEASE_IMAGE}"}; do
                  docker images --format '{{.Repository}}:{{.Tag}}' "${tmp}"; done); do
    grep -qxF "${name}" "${RELEASE_HISTORY}" || docker rmi "${name}" >/dev/null 2>&1 || true
  done
}

# --- looking before ------------------------------------------------------------------
_names_in() { git ls-tree --name-only "$1" "src/mayinsa/migrations/$2/" 2>/dev/null | sed 's#.*/##'; }
# This package's schema files, then those of any extension in this checkout.
_schema_in() { git ls-tree -r --name-only "$1" src/ 2>/dev/null \
  | sed -n 's#^src/[^/]*/migrations/postgres/\([^/]*\.sql\)$#\1#p' | LC_ALL=C sort; }
_db_list()  { $DC exec -T db psql -U "${DB_USER:-mayinsa}" -d "${DB_NAME:-mayinsa}" -tAc "$1" 2>/dev/null; }

preview_release() { # what ./deploy.sh would do now; it fetches from git and changes nothing else
  load_slot_state
  local target="HEAD" name image done_schema done_data file id scripts
  if [ "${SKIP_GIT_SYNC}" != "1" ] && [ -d .git ]; then
    git fetch -q "${GITHUB_REMOTE}" || die "git fetch failed"
    target="${GITHUB_REMOTE}/${GITHUB_BRANCH}"
  fi
  name="$(git rev-parse "${target}")"
  echo "Live now:    $(tail -n 1 "${RELEASE_HISTORY}" 2>/dev/null || echo "$(git rev-parse HEAD) (no release is written down yet)")"
  echo "Would go up: ${name}  $(git log -1 --format=%s "${target}")"
  echo "Commits:     $(git rev-list --count "HEAD..${target}" 2>/dev/null || echo '?') new"

  if [ -n "${RELEASE_IMAGE}" ]; then
    image="${RELEASE_IMAGE}:${name}"
    if docker manifest inspect "${image}" >/dev/null 2>&1; then echo "Image:       ${image}, ready to download"
    else echo "Image:       ${image} CANNOT BE READ. The deploy would stop there."; fi
  else
    echo "Image:       built on this server"
  fi

  echo "Database changes waiting:"
  if done_schema="$(_db_list 'SELECT version FROM fg_migrations')" \
     && done_data="$(_db_list "SELECT id FROM fg_deploy_migrations WHERE status = 'applied'")"; then
    for file in $(_schema_in "${target}"); do
      case "${file}" in *pgvector*) [ "${WITH_EMBEDDINGS}" = "1" ] || continue ;; esac
      printf '%s\n' "${done_schema}" | grep -qxF "${file%.sql}" || echo "  before the switch: ${file%.sql}"
    done
    for file in $(_names_in "${target}" post_deploy | grep '^m[0-9].*\.py$'); do
      id="$(git show "${target}:src/mayinsa/migrations/post_deploy/${file}" | sed -n 's/^ID *= *"\(.*\)"$/\1/p')"
      printf '%s\n' "${done_data}" | grep -qxF "${id}" && continue
      if git show "${target}:src/mayinsa/migrations/post_deploy/${file}" | grep -q '^ONE_WAY = True'; then
        echo "  after the previous release is stopped: ${id}. THERE IS NO ROLLBACK AFTER THAT ONE."
      else
        echo "  after the switch: ${id}"
      fi
    done
    echo "  (end of list)"
  else
    echo "  unknown: the database could not be asked"
  fi

  if ! uses_slots; then
    echo "Switch:      in place, with a short gap, because this script does not run the web server here"
    return 0
  fi
  echo "Switch:      from ${ACTIVE_SLOT:-nothing} to $([ -z "${ACTIVE_SLOT}" ] && echo blue || other_slot "${ACTIVE_SLOT}"), the old release stops $((RETIRE_AFTER_SECONDS / 60)) minutes later"
  echo "nginx:"
  scripts="$(mktemp -d)"
  if git archive "${target}" deploy.sh deploy | tar -x -C "${scripts}" \
     && DEPLOY_PROJECT_DIR="${PROJECT_DIR}" bash "${scripts}/deploy.sh" --print-edge > "${scripts}/new.conf" 2>/dev/null; then
    if diff -u "${NGINX_SITE_AVAILABLE}" "${scripts}/new.conf" 2>/dev/null | tail -n +3 > "${scripts}/diff"; [ -s "${scripts}/diff" ]; then
      sed 's/^/  /' "${scripts}/diff"
    else
      echo "  no change"
    fi
  else
    echo "  unknown: that release's scripts could not say"
  fi
  rm -rf "${scripts}"
}

rollback_release() {
  load_slot_state
  finish_cut_switch
  local live previous target
  live="$(tail -n 1 "${RELEASE_HISTORY}" 2>/dev/null || true)"
  previous="$(tail -n 2 "${RELEASE_HISTORY}" 2>/dev/null | head -n 1 || true)"
  if [ -z "${previous}" ] || [ "${previous}" = "${live}" ]; then
    [ ! -f "${ONE_WAY_NOTE}" ] \
      || die "there is no way back: a data step on $(cat "${ONE_WAY_NOTE}") removed what earlier releases need. Restore a backup, or fix forward."
    die "no earlier release is kept on this server"
  fi
  log "going back from ${live} to ${previous}"
  if ! uses_slots; then
    replace_in_place "${previous}" || die "the earlier release failed its checks; ${live} was put back"
    target="blue"; ACTIVE_SLOT="blue"
  else
    target="$(other_slot "${ACTIVE_SLOT}")"
    RETIRE_AT=""; save_slot_state
    if [ "$(slot_image "${target}")" != "${previous}" ] || ! slot_ready "${target}"; then
      start_slot "${target}" "${previous}"
      slot_passes "${target}" || { give_up_on "${target}"
        die "the earlier release failed its checks. ${live} is still live."; }
    fi
    switch_to "${target}" || { give_up_on "${target}"; die "could not switch. ${live} is still live."; }
  fi
  go_live "${target}" "${previous}"
  head -n -1 "${RELEASE_HISTORY}" > "${RELEASE_HISTORY}.tmp" && mv "${RELEASE_HISTORY}.tmp" "${RELEASE_HISTORY}"
  log "rolled back: ${previous} is live. The database was not changed."
  log "The next ./deploy.sh deploys ${GITHUB_BRANCH} again, so fix or revert the commit first."
}
