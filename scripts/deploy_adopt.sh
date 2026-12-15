# shellcheck shell=bash
# The adapter from the product's former name to its own, for a server deployed before
# the rename: it keeps that server's settings, its database and its edge. Sourced by
# deploy.sh (which defines log, warn, die, own_get and upsert_env_var and runs in the
# project folder). Every function is idempotent and does nothing on a server the former
# build never ran on.
#
# Retire this file and its calls in deploy.sh in one change once no server holds state
# under the former names: its database moved to the new role, database and volume
# (docs/ops/deploying.md, "The rename") and its .env carries no FG_ key.

ADOPT_FORMER_APP="foreground"

# adopt_env_file <file>: every FG_KEY=value line becomes KEY=value, the last of
# duplicates winning as the loaders read them. A non-empty KEY already there wins over
# its FG_ form; an empty one gives way to it. FG_ENV_PATH and FG_PARENT_ENV_PATH go: no
# build reads another settings file any more. The file as it was is kept beside it.
adopt_env_file() {
  local f="$1" tmp
  [ -f "$f" ] || return 0
  grep -qE '^FG_[A-Za-z0-9_]*=' "$f" || return 0
  cp -p "$f" "${f}.pre-rename.bak"; chmod 600 "${f}.pre-rename.bak"
  tmp="$(mktemp)"
  awk '
    function key(line) { sub(/=.*/, "", line); return line }
    function value(line) { return substr(line, index(line, "=") + 1) }
    function blank(v) { sub(/\r$/, "", v); return v == "" }
    NR == FNR {
      if ($0 ~ /^FG_[A-Za-z0-9_]*=/) {
        k = substr(key($0), 4)
        if (k != "ENV_PATH" && k != "PARENT_ENV_PATH") { last[k] = FNR; given[k] = !blank(value($0)) }
      } else if ($0 ~ /^[A-Za-z_][A-Za-z0-9_]*=/) {
        k = key($0)
        seen[k] = 1
        if (!blank(value($0))) plain[k] = 1
      }
      next
    }
    /^FG_[A-Za-z0-9_]*=/ {
      k = substr(key($0), 4)
      if ((k in last) && last[k] == FNR && !(k in plain) && (given[k] || !(k in seen)))
        print k "=" value($0)
      next
    }
    /^[A-Za-z_][A-Za-z0-9_]*=/ {
      k = key($0)
      if (blank(value($0)) && (k in given) && given[k]) next
    }
    { print }
  ' "$f" "$f" > "$tmp"
  cat "$tmp" > "$f"; rm -f "$tmp"
  chmod 600 "$f"
  log "settings renamed without the FG_ prefix (the file as it was: ${f}.pre-rename.bak)"
}

# adopt_bundled_db: a server whose bundled Postgres the former compose file created
# keeps it. That file named the volume <project>_fg_pgdata and the role, database and
# password after the former name; under new names compose would start an EMPTY
# database. The names are pinned in .env (DATABASE_URL only when none is set: a server
# on an external database keeps its own).
adopt_bundled_db() {
  [ -n "$(own_get DB_VOLUME)" ] && return 0
  local project volume
  project="${COMPOSE_PROJECT_NAME:-$(basename "$PWD")}"
  project="$(printf '%s' "$project" | tr '[:upper:]' '[:lower:]' | tr -cd 'a-z0-9_-')"
  volume="${project}_fg_pgdata"
  docker volume inspect "$volume" >/dev/null 2>&1 || return 0
  upsert_env_var DB_VOLUME "$volume"
  upsert_env_var DB_USER "$ADOPT_FORMER_APP"
  upsert_env_var DB_NAME "$ADOPT_FORMER_APP"
  upsert_env_var DB_PASSWORD "$ADOPT_FORMER_APP"
  if [ -z "$(own_get DATABASE_URL)" ]; then
    upsert_env_var DATABASE_URL \
      "postgresql://${ADOPT_FORMER_APP}:${ADOPT_FORMER_APP}@db:5432/${ADOPT_FORMER_APP}"
  fi
  log "kept the existing database: volume ${volume}, role and database ${ADOPT_FORMER_APP} (pinned in .env)"
}

# retire_former_edge: once the full vhost under the new name is installed (nginx -t
# passed) for DOMAIN, take out the former deploy.sh's vhost for that same domain, its
# Cloudflare include and its renewal cron. Only files that former deploy.sh wrote are
# touched (its header, its one cron line), and a vhost for another domain stays (a
# domain move keeps the old address answering until someone retires it); a failing
# nginx -t puts the vhost back.
retire_former_edge() {
  local site="/etc/nginx/sites-available/${ADOPT_FORMER_APP}.conf"
  local link="/etc/nginx/sites-enabled/${ADOPT_FORMER_APP}.conf"
  local realip="/etc/nginx/${ADOPT_FORMER_APP}-cf-realip.conf"
  local cron="/etc/cron.d/${ADOPT_FORMER_APP}-certbot-renew"
  local bak
  [ "$site" = "$NGINX_SITE_AVAILABLE" ] && return 0
  if [ -f "$site" ] && head -n 1 "$site" | grep -q '^# Managed by Foreground deploy.sh' \
     && grep -qE "^[[:space:]]*server_name[[:space:]]+${DOMAIN//./\\.};" "$site"; then
    bak="$(mktemp)"; cp -p "$site" "$bak"
    rm -f "$link" "$site"
    if ! nginx -t; then
      cp -p "$bak" "$site"; ln -sf "$site" "$link"; rm -f "$bak"
      die "nginx config test failed without the former vhost (put back: ${site})"
    fi
    rm -f "$bak"
    systemctl reload nginx
    log "retired the former vhost ${site}"
  fi
  if [ -f "$realip" ] && [ ! -e "$site" ]; then rm -f "$realip"; fi
  if [ -f "$cron" ] && grep -q 'certbot renew' "$cron" && [ "$(wc -l < "$cron")" -le 1 ]; then
    rm -f "$cron"
  fi
}
