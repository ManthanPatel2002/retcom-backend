#!/usr/bin/env bash
# Deploy the latest main of all three repos (called by GitHub Actions through deploy-gate.sh, or by hand).
# Steps: pull (fast-forward only) -> build images -> migrations -> restart -> health check.
# On failure: images and code roll back to the previous version automatically (DB migrations are forward-only).
# Usage: deploy.sh [frontend|backend|stock-market|all]
source "$(dirname "$(readlink -f "$0")")/lib.sh"
TRIGGER="${1:-all}"
exec 9>"$RETCOM_HOME/.deploy.lock"
flock -w 900 9 || { log "another deploy is running"; exit 75; }
REPOS=(frontend backend stock-market)
IMAGES=(retcom-api retcom-web retcom-market)

declare -A PREV
for r in "${REPOS[@]}"; do PREV[$r]="$(git -C "$RETCOM_HOME/$r" rev-parse HEAD)"; done

rollback() {
  log "ROLLBACK: restoring previous code and images"
  for r in "${REPOS[@]}"; do git -C "$RETCOM_HOME/$r" reset -q --hard "${PREV[$r]}"; done
  for i in "${IMAGES[@]}"; do
    docker image inspect "$i:previous" >/dev/null 2>&1 && docker tag "$i:previous" "$i:current"
  done
  dc up -d --remove-orphans || true
  ping_hc deploy /fail
  exit 1
}

log "deploy started (trigger: $TRIGGER)"
for r in "${REPOS[@]}"; do
  git -C "$RETCOM_HOME/$r" fetch -q origin main
  git -C "$RETCOM_HOME/$r" merge -q --ff-only origin/main
  log "$r: ${PREV[$r]:0:8} -> $(git -C "$RETCOM_HOME/$r" rev-parse --short=8 HEAD)"
done

for i in "${IMAGES[@]}"; do
  docker image inspect "$i:current" >/dev/null 2>&1 && docker tag "$i:current" "$i:previous"
done

dc build --pull || rollback
dc up -d --wait db redis || rollback
dc run --rm --no-deps -T md alembic upgrade head || rollback        # news, advisor, md schemas
dc run --rm --no-deps -T api alembic upgrade head || rollback       # public, app, paper schemas
"$BACKEND/deploy/db-roles.sh" || rollback
dc up -d --remove-orphans || rollback

for _ in $(seq 1 30); do
  if curl -fsS -m 5 -o /dev/null http://127.0.0.1:8080/api/health; then
    log "healthy"; docker image prune -f >/dev/null; ping_hc deploy; log "deploy done"; exit 0
  fi
  sleep 5
done
log "health check failed"
rollback
