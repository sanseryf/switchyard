# Deploying Switchyard

A single host is enough: one service process (ingest + API) and one worker process
(retries). The queue is the SQLite file, so there is no broker to operate, and no
second worker.

## Layout

| Path | Purpose |
| --- | --- |
| `/opt/switchyard` | the checkout or unpacked wheel, with its virtualenv |
| `/etc/switchyard/routes.yaml` | routes and secrets configuration |
| `/etc/switchyard/switchyard.env` | `GITHUB_WEBHOOK_SECRET` (mode 600, root:switchyard) |
| `/var/lib/switchyard/switchyard.db` | events, deliveries and dead letters |

## systemd

```bash
sudo useradd --system --home /opt/switchyard --shell /usr/sbin/nologin switchyard
sudo install -d -o switchyard -g switchyard /var/lib/switchyard
sudo install -d -o root -g switchyard -m 750 /etc/switchyard

sudo cp deploy/switchyard.service deploy/switchyard-worker.service /etc/systemd/system/
sudo cp deploy/switchyard.env.example /etc/switchyard/switchyard.env
sudo chmod 600 /etc/switchyard/switchyard.env
sudo editor /etc/switchyard/routes.yaml

sudo systemctl daemon-reload
sudo systemctl enable --now switchyard.service switchyard-worker.service
```

Point the route file's `database:` at `/var/lib/switchyard/switchyard.db`. The
`max_body_bytes` option in the route file caps inbound webhook bodies; its default is
10 MiB. If a route sets a header like `Authorization: Bearer ${DESTINATION_TOKEN}`, put
`DESTINATION_TOKEN` in `/etc/switchyard/switchyard.env`; a missing variable stops
startup.

## Reverse proxy

Keep `/webhooks/*` public but the dashboard (`/`), `/ui`, `/dlq` and `/events` private.
With Nginx Proxy Manager (the reference stack) that is two proxy hosts or one host plus
an access list; with Tailscale, bind Switchyard to the tailnet interface and expose the
webhook path through the tunnel only.

Set `allowed_hosts` in the route file to the public hostname(s) the proxy forwards,
for example `allowed_hosts: [hooks.example.com]`. The default allows loopback and
`testserver` only, so a proxy deployment must name its host explicitly. For defence in
depth, set `admin_password_env` to an environment variable from `switchyard.env` and
give the dashboard/API credentials with HTTP Basic auth; `/webhooks/*` and `/health`
stay unauthenticated.

GitHub must reach `https://<host>/webhooks/github` over TLS, with content type
`application/json` and the same secret as `GITHUB_WEBHOOK_SECRET`.

## Docker

```bash
docker build -t switchyard .
docker run --rm -p 127.0.0.1:8080:8080 \
  -v /etc/switchyard:/config:ro \
  -v /var/lib/switchyard:/var/lib/switchyard \
  -e GITHUB_WEBHOOK_SECRET=... \
  switchyard serve --config /config/routes.yaml --host 0.0.0.0 --port 8080
```

The route file must be `/config/routes.yaml` and must point `database:` at
`/var/lib/switchyard/switchyard.db`; relative schema paths resolve from `/config`.
Mount the whole config directory, not just the YAML file.
Run a second container with `switchyard worker --config /config/routes.yaml`.
Both must share the same `/var/lib/switchyard` volume and the same route file, and
only one worker may run.

## Backup

The database is the state. A nightly `sqlite3 switchyard.db ".backup backup.db"` (or
`cp` while the services are stopped) is enough; dead letters are the part you cannot
reconstruct. Old delivered history is pruned with
`switchyard prune --config /etc/switchyard/routes.yaml --older-than-days 30`; preview
with `--dry-run` first. Add `--include-dead-letters` only when your audit window allows
removing replayable failures. The API and worker must run with the same route file and
the same database path.

## Health

`GET /health` checks that the SQLite schema exists, can take a write lock and has a
recent worker heartbeat. It returns 503 when the database is missing, read-only or
locked, or when the retry worker is missing/stale. Run the worker unit alongside the
service; run a full `PRAGMA quick_check` from an explicit maintenance action instead of
every probe. The worker logs one JSON object per delivery outcome (`delivery_id`,
`event_id`, `route_id`, `result`) and an aggregate count line, so `journalctl -u
switchyard-worker` is the retry history.
