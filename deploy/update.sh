#!/usr/bin/env bash
# Update the receptionist to the newest image (or the tag in APP_TAG in .env).
# Also picks up changed tenant YAML files from the repo.
# Usage: /opt/wa-receptionist/deploy/update.sh
# Rollback: set APP_TAG=sha-<short> in .env, then run this script again.
set -euo pipefail
cd "${WA_DIR:-/opt/wa-receptionist}"

if [ -d .git ]; then
  echo "==> Updating repo files (compose, tenants, scripts)"
  git pull --ff-only
fi

echo "==> Backup before update"
./deploy/backup.sh > /dev/null && echo "    ok"

echo "==> Pulling image"
docker compose pull app

echo "==> Restarting (tables are created automatically)"
docker compose up -d --force-recreate app

echo "==> Waiting for health check"
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:3020/health > /dev/null 2>&1; then
    echo "    healthy: $(curl -fsS http://127.0.0.1:3020/health)"
    docker image prune -f > /dev/null
    docker compose ps
    exit 0
  fi
  sleep 2
done

echo "!! App is not healthy after 60 s. Logs:"
docker compose logs --tail 50 app
exit 1
