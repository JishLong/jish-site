#!/usr/bin/env bash
# One-command setup for the jish.site stack.
# Creates the local secret on first run, starts everything, and copies the
# Floodgate key from the proxy to the backend and Geyser. Safe to re-run.
set -euo pipefail

cd "$(dirname "$0")"

# 1. Secret: generate .env on first run only. Never committed (see .gitignore).
if [ ! -f .env ]; then
  if ! command -v openssl >/dev/null 2>&1; then
    echo "openssl is required to generate the forwarding secret" >&2
    exit 1
  fi
  printf 'FORWARD_SECRET=%s\n' "$(openssl rand -hex 32)" > .env
  chmod 600 .env
  echo "Created .env with a new forwarding secret."
fi

# 2. Proxy secret file: written from .env every run, so it always matches the backend.
#    Gitignored; it is mounted into the proxy container.
FORWARD_SECRET=$(grep '^FORWARD_SECRET=' .env | cut -d= -f2-)
printf '%s\n' "$FORWARD_SECRET" > proxy/config/forwarding.secret
chmod 600 proxy/config/forwarding.secret

# 3. Start everything.
docker compose up -d --remove-orphans

# 4. Floodgate key: the proxy creates it on first start. Wait for it, then
#    share it with the backend and Geyser so Bedrock logins work.
KEY_SRC=/server/plugins/floodgate/key.pem
echo "Waiting for the proxy to create the Floodgate key..."
for _ in $(seq 1 60); do
  if docker compose exec -T proxy test -f "$KEY_SRC" 2>/dev/null; then
    break
  fi
  # Stop waiting as soon as the proxy is not running (e.g. crash-looping).
  if [ "$(docker inspect -f '{{.State.Running}}' "$(docker compose ps -q proxy)" 2>/dev/null)" != "true" ]; then
    echo "The proxy is not running, so it cannot create the key." >&2
    echo "Check: docker compose logs --tail 80 proxy" >&2
    exit 1
  fi
  sleep 5
done

if ! docker compose exec -T proxy test -f "$KEY_SRC" 2>/dev/null; then
  echo "Floodgate key not found yet. Check: docker compose logs proxy" >&2
  exit 1
fi

TMP_KEY=$(mktemp)
trap 'rm -f "$TMP_KEY"' EXIT
docker compose cp "proxy:$KEY_SRC" "$TMP_KEY"

# Backend Floodgate and Geyser both need the same key.
docker compose exec -T backend mkdir -p /data/plugins/floodgate
docker compose cp "$TMP_KEY" backend:/data/plugins/floodgate/key.pem
docker compose exec -T proxy mkdir -p /server/plugins/Geyser-Velocity
docker compose cp "$TMP_KEY" proxy:/server/plugins/Geyser-Velocity/key.pem

docker compose restart proxy backend
echo "Done. Logs: docker compose logs -f proxy backend"
