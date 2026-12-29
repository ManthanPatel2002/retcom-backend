#!/usr/bin/env bash
# Create the production secret files on the VM (run as user retcom). Never overwrites an existing value.
# Generated values are random and never printed. Keys you own are read with hidden prompts.
# Files: /opt/retcom/secrets/{prod.env,angel.env,news.env} (mode 600).
source "$(dirname "$(readlink -f "$0")")/lib.sh"
umask 077
mkdir -p "$RETCOM_SECRETS"
P="$RETCOM_SECRETS/prod.env"; A="$RETCOM_SECRETS/angel.env"; N="$RETCOM_SECRETS/news.env"
touch "$P" "$A" "$N"; chmod 600 "$P" "$A" "$N"

has() { grep -qE "^$2=" "$1"; }
gen() { has "$1" "$2" || { printf '%s=%s\n' "$2" "$(openssl rand -hex "$3")" >> "$1"; echo "generated $2"; }; }
ask() {  # file name prompt secret(1/0) optional(1/0)
  has "$1" "$2" && { echo "kept $2"; return; }
  local v; if [ "$4" = 1 ]; then read -rsp "$3: " v; echo; else read -rp "$3: " v; fi
  if [ -z "$v" ]; then [ "$5" = 1 ] && { echo "skipped $2"; return; }; echo "$2 is required"; exit 1; fi
  printf '%s=%s\n' "$2" "$v" >> "$1"; echo "saved $2"
}

gen "$P" POSTGRES_PASSWORD 24
gen "$P" REDIS_PASSWORD 24
gen "$P" JWT_SECRET 32
gen "$P" ADVISOR_DB_PASSWORD 24
# Web Push VAPID pair (P-256): private = raw 32 bytes, public = uncompressed point, both base64url.
if ! has "$P" VAPID_PRIVATE_KEY; then
  b64u() { base64 -w0 | tr '+/' '-_' | tr -d '='; }
  pem="$(openssl ecparam -name prime256v1 -genkey -noout)"
  printf 'VAPID_PRIVATE_KEY=%s\n' "$(printf '%s\n' "$pem" | openssl ec -outform DER 2>/dev/null | tail -c +8 | head -c 32 | b64u)" >> "$P"
  printf 'VAPID_PUBLIC_KEY=%s\n' "$(printf '%s\n' "$pem" | openssl ec -pubout -outform DER 2>/dev/null | tail -c 65 | b64u)" >> "$P"
  unset pem; echo "generated VAPID_PRIVATE_KEY, VAPID_PUBLIC_KEY"
fi
ask "$P" PUBLIC_ORIGIN "Public URL, e.g. https://app.example.com" 0 0
ask "$P" OPENROUTER_API_KEY "OpenRouter API key for the AI advisor (Enter = off: plain summaries)" 1 1
ask "$A" ANGEL_API_KEY "Angel One SmartAPI API key" 1 0
ask "$A" ANGEL_CLIENT_CODE "Angel One client code" 1 0
ask "$A" ANGEL_PIN "Angel One PIN" 1 0
ask "$A" ANGEL_TOTP_SECRET "Angel One TOTP secret (base32)" 1 0
ask "$N" BLS_API_KEY "BLS API key (Enter = skip)" 1 1
echo "done; names only were printed."
