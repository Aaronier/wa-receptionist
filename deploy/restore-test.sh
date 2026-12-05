#!/usr/bin/env bash
# Proves the latest backup can be restored, WITHOUT touching the live database:
# restores into a temporary database "restore_test", counts rows, then drops it.
set -euo pipefail

BACKUP_ROOT="${BACKUP_ROOT:-/var/backups/wa-receptionist}"
WA_DIR="${WA_DIR:-/opt/wa-receptionist}"
DC="docker compose -f $WA_DIR/docker-compose.yml"

LATEST="$(find "$BACKUP_ROOT/daily" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort -r | head -1 || true)"
[ -n "$LATEST" ] || { echo "No backup found in $BACKUP_ROOT/daily"; exit 1; }
DUMP="$LATEST/db.dump"
echo "Testing restore of $DUMP"

$DC exec -T db sh -c 'dropdb -U "$POSTGRES_USER" --if-exists restore_test && createdb -U "$POSTGRES_USER" restore_test'
$DC exec -T db sh -c 'pg_restore -U "$POSTGRES_USER" -d restore_test --no-owner' < "$DUMP"

$DC exec -T db sh -c 'psql -U "$POSTGRES_USER" -d restore_test -Atc "
  select '\''bookings: '\'' || count(*) from bookings;
  select '\''conversations: '\'' || count(*) from conversations;
  select '\''messages: '\'' || count(*) from messages;"'

$DC exec -T db sh -c 'dropdb -U "$POSTGRES_USER" restore_test'
echo "Restore test OK (temporary database removed, live data untouched)."
