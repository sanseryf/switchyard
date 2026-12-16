# Switchyard

![CI](https://github.com/sanseryf/switchyard/actions/workflows/ci.yml/badge.svg)

> **A webhook router that explains its failures.** Signed ingest, deduplication,
> routing, retries with backoff, and a dead-letter queue where every entry carries
> the grouped validation report that stopped it.

**Status: v0.10.0.** Milestones M1–M3 are built: signed GitHub ingest, routing,
reliable delivery and the DLQ. The Assay validation stage (M8 in the Assay
architecture) is wired through the HTTP API: a payload Assay rejects is dead-lettered
with its report attached, so the queue answers *why* instead of *what*. The dashboard
is served by the same process.

![Switchyard dashboard at night](docs/ui.png)

The masthead toggle switches to a warm parchment day scheme and remembers the choice.

## Watch it run

[![Switchyard walkthrough poster](docs/demo/switchyard-demo-poster.png)](docs/demo/switchyard-demo.mp4)

[Play the 26-second captioned walkthrough](docs/demo/switchyard-demo.mp4). It shows a
signed webhook, an Assay rejection in the DLQ, a delivery failure, a successful replay
and operator lookup against a real receiver. Details are in
[docs/demo/README.md](docs/demo/README.md).

```text
GitHub ──POST + HMAC──▶  ingest ──▶ events + deliveries (SQLite) ──▶ dispatcher
                          │                                             │
                    verify signature                                    ├─ Assay validation ──reject──▶ DLQ + report
                    dedupe delivery id                                  ├─ delivery 2xx ──▶ destination
                                                                        └─ retries exhausted ──▶ DLQ
                                                                                 ▲
                                                                        replay ──┘
```

## Why this exists

Webhooks fail quietly. A destination returns 500 for an hour, the sender gives up, and
the only record of the lost work is a log line nobody reads. Or the destination accepts
the payload and rejects it later, and the sender has no idea which field was wrong.

Switchyard makes three promises:

1. **A webhook is accepted once.** The GitHub delivery id is a unique key, so a retried
   or replayed webhook does not create a second event. Delivery to the destination is
   at-least-once; use the stable `delivery` id to dedupe there.
2. **Nothing accepted is lost.** The event and all route deliveries commit in one
   transaction; every delivery attempt is in SQLite, and exhausted retries become dead
   letters, not silence.
3. **Every dead letter explains itself.** When Assay rejects a payload, its grouped
   report (root causes, paths, hints, samples) is stored with the dead letter and
   returned by the API and the CLI.

## Quick start

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). Assay is needed for the
validation demo; everything else runs without it.

```bash
uv sync --extra dev
```

Terminal 1, Assay's API (from the Assay checkout):

```bash
cd ../assay
uv sync --extra api
uv run assay serve --port 8000
```

Terminal 2, a destination that prints what it receives:

```bash
cd switchyard
uv run python examples/receiver.py
```

Terminal 3, Switchyard:

```bash
# PowerShell: $env:GITHUB_WEBHOOK_SECRET = "dev-secret"
export GITHUB_WEBHOOK_SECRET=dev-secret
uv run switchyard serve --config examples/routes.yaml --port 8080
```

Terminal 4, send a signed webhook:

```bash
# PowerShell: $env:GITHUB_WEBHOOK_SECRET = "dev-secret"
export GITHUB_WEBHOOK_SECRET=dev-secret
uv run python examples/send_webhook.py --event member --delivery d-001 \
  --payload examples/bad-member.json
```

The payload has `zip: 7030` where the schema requires a five-digit string, so Assay
rejects it and nothing reaches the receiver. The DLQ shows why:

```text
$ uv run switchyard dlq --config examples/routes.yaml
#1  validation  members-to-sink  2026-11-24 21:58 · assay: 1 group, 1 error
```

`GET /dlq/1` returns the full report: the fingerprint, `members[*].zip`, the hint about
leading zeros, and the sample values. In the web UI of your API client:

```bash
curl -s localhost:8080/dlq/1 | jq '.report.groups[0]'
```

Now send the good payload (new delivery id) and watch the receiver print it:

```bash
uv run python examples/send_webhook.py --event member --delivery d-002 \
  --payload examples/good-member.json
```

## Dashboard

`switchyard serve` also serves a dashboard at <http://127.0.0.1:8080>:

- totals for events, delivered, pending and dead-lettered deliveries
- the loaded routes, with a marker for routes that validate with Assay
- recent events and their per-route status
- deliveries with a status filter and the last error
- the dead-letter queue, filtered by reason. Clicking a row shows the stored Assay report
  (path, message, hint, samples), the delivery body and the original payload, with a
  Replay button.

It refreshes every five seconds, pauses while a dead letter is open, and reads only from
the local database. Keep it on a private network: it shows payload bodies and delivery
history. The dashboard uses `/ui/stats`, `/ui/events`, `/ui/deliveries`, `/ui/routes` and
the existing `/dlq` endpoints.

The interface has two schemes: near-black forest night and warm parchment day, toggled in
the masthead and remembered in `localStorage`. Type is self-hosted: Fraunces for display,
Inter for UI and JetBrains Mono for paths and values. No external assets, no CDN.

## How it works

### Ingest

`POST /webhooks/github` verifies `X-Hub-Signature-256` with HMAC-SHA256 over the exact
bytes, using the secret named by `secret_env` (default `GITHUB_WEBHOOK_SECRET`). A bad
or missing signature is `401`; a missing `X-GitHub-Delivery` is `400`; a repeat delivery
id returns `200 {"duplicate": true}` without creating another event. A body over
`max_body_bytes` returns `413`. A transform that does not resolve returns `500` and is
not stored, so GitHub's retry is not swallowed as a duplicate while the route is broken.

### Routing

Routes are YAML, validated with Pydantic at startup. Unknown keys, duplicate ids and a
missing validation schema fail before the server binds.

```yaml
database: state/switchyard.db
secret_env: GITHUB_WEBHOOK_SECRET
routes:
  - id: pushes-to-sink
    event: push                  # exact event name, or "*"
    destination: http://127.0.0.1:9100/hook
    transform:                   # optional: shape the outgoing JSON
      repository: payload.repository.full_name
      event: event
    headers:                     # optional: destination headers
      Authorization: Bearer ${DESTINATION_TOKEN}
    retries: 3
```

`event` matches `X-GitHub-Event`; `action` optionally matches `payload.action`. Without
`transform`, the destination receives `{event, delivery, payload}`. Header values expand
`${ENV}` at config load; a missing variable fails startup, and headers are not returned
by the dashboard API or `GET /ui/routes`.

Top-level options in the route file:

| Option | Default | Meaning |
| --- | --- | --- |
| `database` | `switchyard.db` | SQLite path, resolved relative to the route file |
| `secret_env` | `GITHUB_WEBHOOK_SECRET` | Environment variable holding the webhook secret |
| `poll_interval_seconds` | `2.0` | Worker sleep between due-delivery passes |
| `backoff_seconds` | `5.0` | Base for capped exponential retry backoff |
| `max_body_bytes` | `10485760` | Reject webhook bodies larger than this |
| `allowed_hosts` | `localhost`, `127.0.0.1`, `testserver` | Accepted `Host` headers; add the public hostname when behind a proxy |
| `admin_username` | `admin` | Username for optional HTTP Basic auth |
| `admin_password_env` | unset | Environment variable that enables Basic auth for `/`, `/ui`, `/dlq` and `/events`; missing value fails startup |
| `worker_stale_seconds` | `30.0` | `/health` fails when the retry worker heartbeat is older than this |
| `routes` | empty | The route list |

Each route also accepts `headers` for destination authentication. Header values may use
`${ENV}` placeholders; a missing variable, control character or non-ASCII value fails at
startup. `GET /health` checks the schema, a short write lock and the retry worker
heartbeat, returning 503 when the database is unusable or the worker is missing/stale.
Run the worker alongside `serve`; a serving process alone cannot retry deliveries.

Transform expressions must be dotted paths; malformed expressions, invalid destinations,
invalid schemas and external schema references fail at startup. A route's `assay` block
accepts either `schema` or `schema_path`, not both. The schema must be self-contained
because Assay's HTTP API deliberately does not resolve external refs.

### Delivery

The dispatcher makes the first attempt in a background task and retries from the worker
(`switchyard worker`, or `--once` from cron) with capped exponential backoff. Deliveries
are leased with an atomic claim before sending, so the serving process and the worker
cannot claim the same attempt; a crashed claimant is retried after the lease expires.
A delivery is dead after `retries + 1` attempts. Every attempt and error is persisted.
The worker logs one JSON line per delivery outcome and an aggregate count, and writes a
heartbeat every loop. `/health` reports the heartbeat age and fails when it is stale.

**Route lifecycle.** Routes are matched at ingest, and each delivery stores its route id,
destination and body. Later attempts, including replay, use the stored destination and
body; validation, headers and retry policy come from the route configuration current at
attempt time. Adding a route affects future webhooks only. Removing or renaming a route
does not reroute queued work: its pending deliveries dead-letter with `reason: route`.
Retired-route dead letters can only be replayed after a route with the same id is
configured again; the stored destination is still used.

### The Assay stage (M8)

```yaml
    assay:
      url: http://127.0.0.1:8000/assay
      schema_path: member.schema.json
      fail_on: error             # or "warning" to be stricter
```

Before delivering, Switchyard posts the original signed UTF-8 body to Assay's
`/assay/batch` `texts` path (derived from the configured `/assay` URL). This preserves
duplicate keys and syntax findings that a parse-and-reserialize would lose. A report
with errors (or warnings, when `fail_on: warning`) dead-letters the payload with
`reason: validation`, the report attached and no delivery attempt. If Assay is
unreachable the delivery is *retried*, then dead-lettered with `reason: assay-error`.
A broken validator must not silently drop traffic. Events created before raw-body
storage fall back to the parsed payload.

### Dead letters and replay

```bash
uv run switchyard dlq --config examples/routes.yaml        # list
uv run switchyard dlq --config examples/routes.yaml --json --reason validation
uv run switchyard events --config examples/routes.yaml --limit 20
uv run switchyard replay 1 --config examples/routes.yaml   # queue and attempt again
uv run switchyard replay 1 --config examples/routes.yaml --idempotency-key change-1234
```

`POST /dlq/{id}/replay` does the same over HTTP. It requires the
`X-Requested-With: switchyard` header, which the dashboard sends; this blocks cross-site
form replay while the UI remains usable. Replay reuses the stored body and destination;
the payload is re-validated before it ships. Ingest and replay deliver due rows for the
event; a row already waiting on backoff is not pulled forward.

Send `Idempotency-Key: <key>` when a caller may retry a replay request. The same key
for the same dead letter returns the existing delivery and `duplicate: true`; reusing
it for a different dead letter returns 409. Replay history is stored and shown in the
dead-letter drawer, including the current delivery status and attempt count. Omitting
the key keeps the original behavior: each request creates a new delivery.

### Operator lookup and resend

`GET /ui/lookup?q=<text>&limit=20&offset=0` searches events, deliveries and dead
letters by event id, delivery id, route, destination or reason and returns `has_more`
per section. The dashboard Lookup panel uses it with previous/next paging. Each delivery
row has a Resend action, backed by `POST /deliveries/{id}/resend`, which queues a fresh
delivery using the stored destination and body. Resend requires the same
`X-Requested-With` and same-origin checks as replay.

Rejected webhook attempts are counted by reason (`signature`, `missing-delivery`,
`invalid-json`, `unconfigured`). `GET /ui/rejections` returns the breakdown and the
dashboard shows the total. The counters persist across restarts.

### Retention

```bash
uv run switchyard prune --config examples/routes.yaml --older-than-days 30 --dry-run
uv run switchyard prune --config examples/routes.yaml --older-than-days 30
uv run switchyard prune --config examples/routes.yaml --older-than-days 30 --include-dead-letters
```

Pruning deletes settled (`delivered`) events and their deliveries older than the cutoff.
Pending deliveries and events with dead letters are kept by default. Use
`--include-dead-letters` to remove old dead letters too, and always preview with
`--dry-run` first. The database otherwise grows with webhook history; schedule the
command after deciding your audit window.

## Deploying

[`deploy/`](deploy/README.md) has systemd units for the service and the single worker,
an env template, and a Dockerfile. The short version: one process serves, one worker
retries, both share one SQLite file, `/dlq` and `/events` stay private while
`/webhooks/github` is public behind TLS.

```bash
mkdir -p state
docker build -t switchyard .
docker run --rm -p 127.0.0.1:8080:8080 \
  -v "$PWD/examples:/config" \
  -v "$PWD/state:/config/state" \
  -e GITHUB_WEBHOOK_SECRET=... \
  switchyard serve --config /config/routes.yaml --host 0.0.0.0 --port 8080
```

Mount the whole config directory, not just `routes.yaml`: relative schema paths
resolve beside the route file, and the example database path is
`state/switchyard.db` relative to `/config`. For a real deployment, set
`database: /var/lib/switchyard/switchyard.db` and mount that directory.

## Design decisions

| Decision | Why |
| --- | --- |
| Dedupe on the GitHub delivery id, not payload hash | GitHub retries the same delivery; two identical payloads can be genuinely different events |
| SQLite as the queue | One file, no broker to operate, and the DLQ is queryable with SQL; the delivery table is the queue |
| Validation failures are dead immediately | A schema mismatch will not fix itself; retrying only wastes the destination's time |
| Validator outages retry | A dead Assay must not look like bad data |
| Replay re-validates | Fixing a mapping should let old dead letters through; a still-bad payload should still fail |
| Report stored as JSON | The DLQ is consumed by the API, the CLI and (later) dashboards; no lossy summary |
| Secret from the environment | A webhook secret in a committed YAML file is a leaked secret |

## Development

```bash
uv run python scripts/verify.py     # format, lint, mypy and tests
uv run pytest                       # unit, delivery, API and CLI tests
uv run pytest --cov=switchyard      # coverage
uv run ruff check .
uv run ruff format --check .
uv run mypy                         # strict
```

CI mirrors Assay: ruff, format check, `mypy --strict`, pytest with a coverage gate, on
Python 3.11 and 3.12, plus Docker and a browser smoke job. The browser job installs
`browser/`, starts the real server and worker, creates a dead letter, and runs
`npm run smoke --prefix browser`.

The browser smoke needs a local Chrome. Locally:

```bash
uv run switchyard serve --config browser/routes.yaml --port 8080
uv run switchyard worker --config browser/routes.yaml
# another terminal
npm ci --prefix browser
npm run smoke --prefix browser
```

## Limitations, stated plainly

- **At-least-once delivery.** A destination must dedupe on `delivery` if it matters; the
  retry after a timeout can genuinely repeat a request that succeeded.
- **Single worker is the supported topology.** Claim tokens and leases make a second
  dispatcher safe, but SQLite and one worker are deliberate for this design; a claim
  lease is the recovery path, not a distributed scheduler.
- **Transform is path extraction**, not a template language.
- **GitHub signatures only.** Other providers sign differently; adding one is a function
  in `security.py` and a header name in the ingest route.
- **Replay uses the stored route destination/body**, so changing a route does not move
  old dead letters to the new destination.
- **The dashboard has no authentication unless configured.** It shows payload bodies and
  delivery history. Set `admin_password_env` to require HTTP Basic auth on operator pages
  and APIs, and keep `allowed_hosts` restricted to the names you actually serve. The
  webhook and `/health` remain unauthenticated. Replay also requires
  `X-Requested-With: switchyard` and rejects a cross-origin `Origin` header.

## Layout

```
src/switchyard/
  config.py      YAML routes → validated models, schema resolution
  security.py    HMAC-SHA256 signature verification
  store.py       SQLite: events, deliveries (the queue), dead letters, replay
  routing.py     matching and transform resolution
  validator.py   Assay HTTP client and the pass/fail rule
  delivery.py    dispatcher: validate, POST, backoff, dead-letter
  api.py         webhook ingest, dashboard routes, DLQ list/detail/replay
  templates/     the dashboard HTML shell
  static/        dashboard CSS, JS and self-hosted fonts
  cli.py         serve, worker, dlq, events, replay, routes
docs/            module map
deploy/          systemd units, env template, Dockerfile notes
examples/        demo routes, schema, payloads, receiver and webhook sender
tests/           security, config, routing, store, delivery, API, CLI, UI, docs
```

[docs/MODULES.md](docs/MODULES.md) maps each module to the README section that explains
it and to its tests. Every module, class and function in `src/switchyard` has a
docstring; `tests/test_docs.py` enforces that.

## License

MIT.
