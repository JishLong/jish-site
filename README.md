# jish-site

Personal web server for jish.site. Caddy serves the files in `site/` over HTTPS, run with Docker Compose.

## Files

- `site/` — the content being served.
- `Caddyfile` — domains and server config.
- `docker-compose.yml` — runs Caddy on ports 80 and 443.

## Deploy

Requires Docker with the Compose plugin. The router must forward TCP 80 and 443 to this machine, and the domain's DNS must point at the home IP.

```bash
git clone <this-repo-url> jish-site
cd jish-site
docker compose up -d
```

Caddy gets the certificate from Let's Encrypt on the first request.

## Update

```bash
git pull
docker compose restart web    # needed after Caddyfile changes; site/ changes apply immediately
```

## Logs and stop

```bash
docker compose logs -f web
docker compose down
```
