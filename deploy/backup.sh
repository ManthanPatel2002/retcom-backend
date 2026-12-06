#!/usr/bin/env bash
# Nightly encrypted Postgres backup: pg_dump (custom format) -> age (public key; the private key stays on your PC)
# -> /opt/retcom/backups (7 kept) -> OCI Object Storage via rclone remote "oci" (30 days kept).
source "$(dirname "$(readlink -f "$0")")/lib.sh"
DEST="$RETCOM_HOME/backups"; mkdir -p "$DEST"; chmod 700 "$DEST"
RECIPIENT_FILE="$RETCOM_SECRETS/backup-recipient.txt"   # age public key (age1...)
[ -s "$RECIPIENT_FILE" ] || { log "missing $RECIPIENT_FILE"; ping_hc backup /fail; exit 1; }
f="$DEST/retcom-$(date -u +%Y%m%dT%H%MZ).dump.age"
if ! dc exec -T db pg_dump -U retcom -d retcom -Fc -Z 6 | age -R "$RECIPIENT_FILE" -o "$f"; then
  rm -f "$f"; log "backup failed"; ping_hc backup /fail; exit 1
fi
log "backup written: $(basename "$f") ($(du -h "$f" | cut -f1))"
ls -1t "$DEST"/retcom-*.dump.age | tail -n +8 | xargs -r rm -f
if [ -s "$RETCOM_SECRETS/rclone.conf" ]; then
  rclone --config "$RETCOM_SECRETS/rclone.conf" copy "$f" oci:retcom-backups/ --s3-no-check-bucket
  rclone --config "$RETCOM_SECRETS/rclone.conf" delete oci:retcom-backups/ --min-age 30d
  log "uploaded to OCI Object Storage"
else
  log "rclone.conf missing: kept local copy only"
fi
ping_hc backup
