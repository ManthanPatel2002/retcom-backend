#!/usr/bin/env bash
# Scheduled jobs (systemd timers). Usage: run-job.sh sync-master|backtest|prune
source "$(dirname "$(readlink -f "$0")")/lib.sh"
job="${1:?job}"
case "$job" in
  sync-master) cmd=(dc run --rm -T md python -m retcom_market.md sync-master) ;;
  backtest)    cmd=(dc run --rm -T md python -m retcom_market.advisor backtest) ;;
  prune)       cmd=(docker image prune -af --filter "until=168h") ;;
  *) echo "unknown job" >&2; exit 2 ;;
esac
log "job $job started"
if "${cmd[@]}"; then log "job $job ok"; ping_hc "${job//-/_}"; else log "job $job FAILED"; ping_hc "${job//-/_}" /fail; exit 1; fi
