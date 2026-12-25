# jish-site: working notes

Personal server for jish.site. Docker Compose runs a Caddy web server, a Velocity proxy, and a Paper 26.4.1 backend. Java and Bedrock players join through the proxy. BlueMap renders a live map served at `/map`.

Read this before changing anything. The first full deploy is still being tested, so verify each step against the logs.

## Layout

- `docker-compose.yml`: all services and pinned versions.
- `Caddyfile`: routes for `jish.site` and `www.jish.site`.
- `site/`: static files served at `/` (currently a placeholder page).
- `proxy/config/velocity.toml`: Velocity config. Mounted directly into the proxy at `/server/velocity.toml`.
- `proxy/config/forwarding.secret`: gitignored. Written by `setup.sh` from `.env`.
- `backend/config/paper-global.yml`: Paper's Velocity forwarding settings. The image copies it to `/data/config/paper-global.yml`.
- `setup.sh`: first-run setup. Creates `.env`, starts the stack, waits for the Floodgate key, and copies it to the backend and Geyser.
- `.env`: gitignored. Holds `FORWARD_SECRET`. Never commit it.

## Services

- **web** (`caddy:2`): serves `site/` at `/`. Serves BlueMap's web files from the `minecraft_data` volume at `/map/`, plus the root paths BlueMap requests (`/assets/*`, `/lang/*`, `/maps/*`, `/tiles/*`, `/settings.json`).
- **proxy** (`itzg/mc-proxy`, Velocity 4.4.1): the only public entry point. Java on TCP 25565. Bedrock on UDP 19132, plus TCP 19132 for Geyser's signaling. Runs Geyser-Velocity and Floodgate-Velocity.
- **backend** (`itzg/minecraft-server`, Paper 26.4.1): not published. Runs with `ONLINE_MODE=FALSE` because Velocity handles login. Plugins: ViaVersion and ViaBackwards 5.13.2, Floodgate, BlueMap 5.31.

Bedrock players connect through Geyser, which runs on the proxy and talks to the backend through Velocity.

## Pinned versions

Everything is pinned on purpose. A `latest` tag once broke the server, so don't add floating versions.

- Paper 26.4.1. The world was saved by a newer build than the 26.4 alpha, so that alpha can't load it.
- Velocity 4.4.1. It needs Java 25, which the image provides.
- Geyser 2.12.2, build 1351.
- Floodgate 2.2.5, build 143.
- ViaVersion and ViaBackwards 5.13.2, from GitHub release jars. Modrinth had no 5.13.2 build for 26.4.1.
- BlueMap 5.31.

The `caddy:2`, `itzg/mc-proxy` and `itzg/minecraft-server` image tags are still floating.

## Deploy

On the server:

```bash
git pull
./setup.sh
docker compose logs -f proxy backend
```

`setup.sh` is safe to re-run. It writes the forwarding secret from `.env`, starts the stack, and copies the Floodgate key after the proxy creates it. It exits early if the proxy stops.

Caddy only reads its config at startup, so after a Caddyfile change, run `docker compose restart web`.

Don't use `docker compose down -v`. The `minecraft_data` volume holds the world.

## Router

Forward TCP 25565, UDP 19132 and TCP 19132 to the server.

## Things that have bitten us

- **Caddy `handle_path`:** `handle_path /map*` also matches `/maps/...`. Use `handle_path /map/*` plus `redir /map /map/`. `handle` and `handle_path` take one path each, so put several paths in a named matcher with `path`, but `handle_path` doesn't accept a named matcher. Validate Caddy changes before pushing. A binary is available at v2.11.9 (`caddy validate`).
- **The `precompressed` gzip lookup in Caddy** doesn't serve `textures.json` when only `textures.json.gz` exists. The `bluemap_files` snippet in the Caddyfile handles that.
- **The itzg proxy image** writes its own default `velocity.toml` and `forwarding.secret` into its volume. Our config must be mounted directly at `/server/...`, not through `/config`. Mounts must be writable, because the image chowns them.
- **Velocity without a `[forced-hosts]` table** falls back to example hosts and refuses to start. Keep the empty table in `velocity.toml`.
- **Paper's config path:** the `backend/config` tree is copied into `/data`. `paper-global.yml` must sit directly under `backend/config/`, not in a nested folder.
- **Secrets in the Paper config:** the image only substitutes variables with the `CFG_` prefix. Use `${CFG_FORWARD_SECRET}`.
- **Bedrock won't connect without TCP 19132.** Geyser's signaling uses TCP.
- **BlueMap commands:** on 5.31, the full-map command is `bluemap update world`. `bluemap render` is not a valid command. Run them with `docker compose exec backend rcon-cli "..."`.
- **Blank or black BlueMap tiles:** check that the textures exist (`/data/bluemap/minecraft-client-*.jar`, `textures.json.gz`) and that the render finished (`rcon-cli "bluemap"` shows the render thread idle).

## Checking things

```bash
docker compose ps
docker compose logs --tail 80 proxy backend web
docker compose exec backend rcon-cli "bluemap"
docker compose exec web sh -c 'find /srv/minecraft/bluemap/web/maps/world/tiles -name "*.png" | wc -l'
```

## Git

Commit to `main` only when asked. Commit messages should describe what changed and why.
