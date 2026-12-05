#!/usr/bin/env bash
# Daily backup of the WhatsApp receptionist.
# Lives at /opt/wa-receptionist/deploy/backup.sh (repo checkout), run by /etc/cron.d/wa-backup as root.
#
# Per run it writes to $BACKUP_ROOT/daily/<timestamp>/:
#   db.dump          pg_dump (custom format) of the database (bookings, conversations)
#   config.tar.gz    .env + docker-compose.yml + tenants/
# Sundays are additionally kept as weekly backups. Old backups are rotated.
# Contains customer/patient data: the folder is root-only (700).
set -euo pipefail

BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/wa-receptionist}"
KEEP_DAILY="${KEEP_DAILY:-7}"
KEEP_WEEKLY="${KEEP_WEEKLY:-4}"
WA_DIR="${WA_DIR:-/opt/wa-receptionist}"

log() { echo "[$(date '+%F %T')] $*"; }
fail() { log "ERROR: $*"; exit 1; }

STAMP="$(date +%F_%H%M)"
TARGET="$BACKUP_ROOT/daily/$STAMP"
umask 077
mkdir -p "$TARGET" "$BACKUP_ROOT/weekly"
chmod 700 "$BACKUP_ROOT"

log "Backup started -> $TARGET"

DC="docker compose -f $WA_DIR/docker-compose.yml"
$DC exec -T db sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$TARGET/db.dump"
$DC exec -T db pg_restore --list < "$TARGET/db.dump" > /dev/null || fail "db.dump is not readable"
log "  db.dump: $(du -h "$TARGET/db.dump" | cut -f1)"

tar czf "$TARGET/config.tar.gz" -C / \
  "${WA_DIR#/}/.env" "${WA_DIR#/}/docker-compose.yml" "${WA_DIR#/}/tenants"
log "  config.tar.gz: $(du -h "$TARGET/config.tar.gz" | cut -f1)"

if [ "$(date +%u)" = "7" ]; then
  cp -al "$TARGET" "$BACKUP_ROOT/weekly/$STAMP"
  log "  weekly copy created"
fi

rotate() { # <dir> <keep>
  find "$1" -mindepth 1 -maxdepth 1 -type d | sort -r | tail -n +"$(( $2 + 1 ))" | xargs -r rm -rf
}
rotate "$BACKUP_ROOT/daily" "$KEEP_DAILY"
rotate "$BACKUP_ROOT/weekly" "$KEEP_WEEKLY"

date +%s > "$BACKUP_ROOT/last-success"
log "Backup finished. Total: $(du -sh "$BACKUP_ROOT" | cut -f1)"
