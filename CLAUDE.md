# jish-site: working notes

Personal server for jish.site. Docker Compose runs a Caddy web server, a Velocity proxy, and a Fabric 26.4.1 backend. The backend runs Distant Horizons server-side so clients get far terrain without visiting those chunks first. Java and Bedrock players join through the proxy. BlueMap renders a live map served at `/map`.

Read this before changing anything. The first full deploy is still being tested, so verify each step against the logs.

## Layout

- `docker-compose.yml`: all services and pinned versions.
- `Caddyfile`: routes for `jish.site` and `www.jish.site`.
- `site/`: static files served at `/` (currently a placeholder page).
- `proxy/config/velocity.toml`: Velocity config. Mounted directly into the proxy at `/server/velocity.toml`.
- `proxy/config/forwarding.secret`: gitignored. Written by `setup.sh` from `.env`.
- `backend/config/config/FabricProxy-Lite.toml`: gitignored. Holds the Velocity forwarding secret for FabricProxy-Lite. Must be recreated on the server (see "Things that have bitten us").
- `setup.sh`: first-run setup. Creates `.env`, starts the stack, waits for the Floodgate key, and copies it to the backend and Geyser. Note: the Fabric backend no longer runs Floodgate, so `setup.sh` may need updating before it is re-run.
- `.env`: gitignored. Holds `FORWARD_SECRET`. Never commit it.

## Services

- **web** (`caddy:2`): serves `site/` at `/`. Serves BlueMap's web files from the `minecraft_data` volume at `/map/`, plus the root paths BlueMap requests (`/assets/*`, `/lang/*`, `/maps/*`, `/tiles/*`, `/settings.json`).
- **proxy** (`itzg/mc-proxy`, Velocity 4.4.1): the only public entry point. Java on TCP 25565. Bedrock on UDP 19132, plus TCP 19132 for Geyser's signaling. Runs Geyser-Velocity and Floodgate-Velocity.
- **backend** (`itzg/minecraft-server`, Fabric 26.4.1): not published. Runs with `ONLINE_MODE=FALSE` because Velocity handles login. Mods come from Modrinth through `MODRINTH_PROJECTS`: fabric-api, viafabric, distanthorizons, viaversion, viabackwards, bluemap, fabricproxy-lite.

Bedrock players connect through Geyser, which runs on the proxy and talks to the backend through Velocity. Geyser and Floodgate are not installed on the backend.

## Pinned versions

Everything is pinned on purpose. A `latest` tag once broke the server, so don't add floating versions.

- Fabric 26.4.1 (loader 0.20.1). The backend moved from Paper on this version.
- Velocity 4.4.1. It needs Java 25, which the image provides.
- Geyser 2.12.2, build 1351 (proxy only).
- Floodgate 2.2.5, build 143 (proxy only).
- Distant Horizons 3.5.0 (Fabric build, `distanthorizons` on Modrinth). Clients need DH 3.5 to receive server LODs.
- ViaFabric 0.4.22 (`viafabric`, Modrinth). ViaVersion and ViaBackwards need it on Fabric. The backend pulls the Modrinth 26.x builds.
- FabricProxy-Lite 2.13.0 (`fabricproxy-lite`) for Velocity modern forwarding.
- BlueMap 5.31 (Fabric build).
- Fabric API 0.170.1+26.4.1.

The Fabric backend mods are pulled with `MODRINTH_ALLOWED_VERSION_TYPE: "alpha"` so that snapshot builds are accepted. Re-check that setting when versions change.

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
- **Fabric config files are not overwritten:** the `backend/config` tree is copied into `/data` only when the target file is missing. If you change `FabricProxy-Lite.toml` after the first start, `docker cp` the new file into `/data/config/` on the server, then restart the backend.
- **FabricProxy-Lite reads its secret from its own file.** It does not take the `FORWARD_SECRET` env var. An empty `secret = ""` gives "Unable to verify player details". Write the value from `proxy/config/forwarding.secret` into the toml with `tr -d '\n'`, and check the length is 64.
- **Floodgate on Fabric crashes on connect.** The Floodgate-Fabric 2.2.8 build failed when injecting into Netty on 26.4.1. The backend runs without it, which means Bedrock identity is not forwarded to the backend.
- **Geyser on the backend clashes with the proxy.** Keep it out of the backend's `MODRINTH_PROJECTS`.
- **Spawn protection:** it is set by `SPAWN_PROTECTION`, not a server command, so changing it needs a backend restart.
- **Bedrock won't connect without TCP 19132.** Geyser's signaling uses TCP.
- **BlueMap commands:** on 5.31, the full-map command is `bluemap update world`. `bluemap render` is not a valid command. Run them with `docker compose exec backend rcon-cli "..."`.
- **Blank or black BlueMap tiles:** check that the textures exist (`/data/bluemap/minecraft-client-*.jar`, `textures.json.gz`) and that the render finished (`rcon-cli "bluemap"` shows the render thread idle).
- **BlueMap won't render on first start:** BlueMap requires `accept-download: true` in `/data/config/bluemap/core.conf` before it can load resources. Set it and run `rcon-cli "bluemap reload"`.

## Checking things

```bash
docker compose ps
docker compose logs --tail 80 proxy backend web
docker compose exec backend rcon-cli "bluemap"
docker compose exec web sh -c 'find /srv/minecraft/bluemap/web/maps/world/tiles -name "*.png" | wc -l'
```

## Git

Commit to `main` only when asked. Commit messages should describe what changed and why.
