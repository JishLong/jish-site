#!/usr/bin/env bash
# Starts the backend for a new season: starts it if it is stopped, waits for the world to
# generate, then installs the datapacks. Does nothing if the backend is already running.
# Cron runs it once, at 17:00 UTC on 2 Jan 2027 (12:00 PM EST), with this crontab line:
#   0 17 2 1 * [ "$(date +\%Y)" = "2027" ] && $HOME/jish-site/host/season-start.sh >> $HOME/season-start.log 2>&1
set -euo pipefail
cd "$(dirname "$0")/.."

if [ -n "$(docker compose ps --status running -q backend)" ]; then
  echo "$(date -Is) backend already running, nothing to do"
  exit 0
fi

echo "$(date -Is) starting backend"
docker compose up -d backend
started=$(docker inspect -f '{{.State.StartedAt}}' "$(docker compose ps -q backend)")

# Wait for this start to finish loading, up to 10 minutes. The world generates on the first start.
for _ in $(seq 1 120); do
  if docker compose logs --no-color --since "$started" backend | grep -q 'Done ('; then
    echo "$(date -Is) server is up"
    break
  fi
  sleep 5
done

sleep 5
./host/install-datapacks.sh
echo "$(date -Is) done"
