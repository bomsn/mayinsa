#!/usr/bin/env bash
# Container entrypoint. Runs migrations on start, then the requested process.
set -euo pipefail

run_migrations() {
  echo "[entrypoint] applying migrations..."
  if [ "${EMBEDDINGS:-off}" = "on" ]; then
    mayinsa-migrate --all
  else
    mayinsa-migrate
  fi
}

case "${1:-serve}" in
  serve)
    workers="${UVICORN_WORKERS:-${WEB_CONCURRENCY:-1}}"
    case "${workers}" in
      ''|*[!0-9]*|0)
        echo "[entrypoint] ERROR: UVICORN_WORKERS must be a positive integer (got '${workers}')" >&2
        exit 1
        ;;
    esac
    oauth_lc="$(printf '%s' "${OAUTH_ENABLED:-true}" | tr '[:upper:]' '[:lower:]')"
    if [ "${workers}" -gt 1 ]; then
      if [ -z "${JWT_SECRET:-}" ] && [ "${oauth_lc}" != "false" ] && [ "${oauth_lc}" != "0" ] && [ "${oauth_lc}" != "no" ] && [ "${oauth_lc}" != "off" ]; then
        echo "[entrypoint] ERROR: multi-worker mode (workers=${workers}) requires JWT_SECRET when OAuth is enabled" >&2
        exit 1
      fi
      if [ -z "${JWT_SECRET:-}" ] && [ -z "${API_TOKEN:-}" ]; then
        echo "[entrypoint] ERROR: multi-worker mode (workers=${workers}) requires JWT_SECRET or API_TOKEN for shared session signing" >&2
        exit 1
      fi
    fi
    run_migrations
    echo "[entrypoint] starting API + MCP on :${PORT:-8080} (workers=${workers})"
    exec uvicorn mayinsa.interfaces.http_api:app --host "${HOST:-0.0.0.0}" \
         --port "${PORT:-8080}" --workers "${workers}" \
         --limit-concurrency "${LIMIT_CONCURRENCY:-64}" \
         --proxy-headers --forwarded-allow-ips="${FORWARDED_ALLOW_IPS:-127.0.0.1,172.16.0.0/12,10.0.0.0/8,192.168.0.0/16}"
    ;;
  migrate)
    run_migrations
    ;;
  embed-worker)
    exec python -m mayinsa.workers.embed_worker
    ;;
  compactor)
    export COMPACTOR_LOOP=1
    exec python -m mayinsa.workers.compactor
    ;;
  *)
    exec "$@"
    ;;
esac
