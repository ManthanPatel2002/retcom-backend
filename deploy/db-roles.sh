#!/usr/bin/env bash
# Idempotent: least-privilege role for the advisor agents running on your PC (over Tailscale).
# advisor schema: read/write; md, news: read only. No access to app (users) or paper schemas.
source "$(dirname "$(readlink -f "$0")")/lib.sh"
pw="$(grep -E '^ADVISOR_DB_PASSWORD=' "$RETCOM_SECRETS/prod.env" | cut -d= -f2-)"
[ -n "$pw" ] || { log "ADVISOR_DB_PASSWORD missing in prod.env"; exit 1; }
# Password goes through stdin (\set), never on a command line. It is hex, so no quoting issues.
{ printf '\\set pw %s\n' "$pw"; cat "$BACKEND/deploy/sql/advisor-role.sql"; } \
  | dc exec -T db psql -v ON_ERROR_STOP=1 -q -U retcom -d retcom -f -
