#!/usr/bin/env bash
# Installs the datapacks into the world's datapacks folder, then reloads them.
#   - datapacks/vanillatweaks/*.zip: committed, because Vanilla Tweaks links are per-selection.
#   - datapacks/modrinth.tsv: each URL is downloaded and its sha256 is checked first.
# Run from the repo root on the server. Mods are not handled here; they come from MODRINTH_PROJECTS.
set -euo pipefail
cd "$(dirname "$0")/.."

WORLD_DP=/data/world/datapacks
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Modrinth packs: download, verify, stage.
while IFS=$'\t' read -r name sha url; do
  [[ -z "$name" || "$name" == \#* ]] && continue
  curl -fsSL -A "jish-site-setup/1.0" -o "$tmp/$name" "$url"
  echo "$sha  $tmp/$name" | sha256sum -c --quiet || { echo "checksum mismatch: $name" >&2; exit 1; }
  echo "verified $name"
done < datapacks/modrinth.tsv

# Stage the committed Vanilla Tweaks packs too.
cp datapacks/vanillatweaks/*.zip "$tmp/"

docker compose exec -T backend mkdir -p "$WORLD_DP"
for f in "$tmp"/*.zip; do
  docker compose cp "$f" "backend:$WORLD_DP/$(basename "$f")" >/dev/null
done
docker compose exec -T backend rcon-cli reload
echo "installed $(ls "$tmp"/*.zip | wc -l) datapacks"
