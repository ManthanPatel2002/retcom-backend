#!/usr/bin/env bash
# Shared helpers for the production scripts on the VM. Sourced, not run.
set -euo pipefail
RETCOM_HOME="${RETCOM_HOME:-/opt/retcom}"
RETCOM_SECRETS="${RETCOM_SECRETS:-$RETCOM_HOME/secrets}"
export RETCOM_SECRETS
BACKEND="$RETCOM_HOME/backend"

dc() {  # docker compose for the production stack
  docker compose -p retcom -f "$BACKEND/docker-compose.prod.yml" --env-file "$RETCOM_SECRETS/prod.env" "$@"
}

log() { printf '%s %s\n' "$(date -u +%FT%TZ)" "$*"; }

ping_hc() {  # optional heartbeat (Healthchecks.io / UptimeRobot heartbeat URL in prod.env as HC_<NAME>_URL)
  local var="HC_${1^^}_URL" suffix="${2:-}"
  local url
  url="$(grep -E "^${var}=" "$RETCOM_SECRETS/prod.env" 2>/dev/null | cut -d= -f2- || true)"
  [ -n "$url" ] && curl -fsS -m 10 --retry 3 -o /dev/null "${url}${suffix}" || true
}
