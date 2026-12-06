#!/usr/bin/env bash
# SSH forced command for the CI deploy key (authorized_keys: command="…/deploy-gate.sh",restrict).
# Accepts exactly "deploy <frontend|backend|stock-market>" and nothing else.
set -euo pipefail
read -r verb repo extra <<<"${SSH_ORIGINAL_COMMAND:-}"
if [ "$verb" != "deploy" ] || [ -n "${extra:-}" ]; then echo "denied" >&2; exit 2; fi
case "$repo" in frontend|backend|stock-market) ;; *) echo "denied" >&2; exit 2 ;; esac
exec "$(dirname "$(readlink -f "$0")")/deploy.sh" "$repo"
