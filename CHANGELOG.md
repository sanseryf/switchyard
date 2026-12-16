# Changelog

All notable changes to Switchyard are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/).

## [0.10.0] - 2026-12-16

### Added

- Operator lookup API and dashboard panel: search events, deliveries and dead letters
  by event id, delivery id, route, destination or reason, with previous/next paging.
- Explicit resend for a stored delivery from the API and the lookup panel.
- Rejected-webhook diagnostics: signature, missing-delivery and invalid-JSON failures
  are counted by reason; the dashboard shows the total and `/ui/rejections` returns the
  breakdown.
- Browser smoke now covers lookup and rejected counts in addition to focus and dialog.

## [0.9.0] - 2026-12-16

### Added

- Replay requests accept an `Idempotency-Key` (API) or `--idempotency-key` (CLI).
  Reusing a key for the same dead letter returns the existing delivery; reusing it for
  a different dead letter returns 409.
- Replay history is stored and shown in the dead-letter drawer with delivery status,
  attempts and timestamp.
- CI now runs a browser smoke job against the real dashboard and a real dead letter;
  it checks focus retention, dialog semantics, inert background and replay history.

## [0.8.0] - 2026-12-16

### Fixed

- Event route counts now use distinct route ids, so replayed deliveries do not inflate
  the dashboard's route count.
- Documented and tested the route lifecycle: queued deliveries keep their stored
  destination/body, removed or renamed routes dead-letter with `reason: route`, and
  retired routes can be replayed only after the same route id is configured again.
- Ingest stores the original UTF-8 signed body and validates it through Assay's raw
  `/assay/batch` `texts` path, so duplicate keys, BOMs and syntax-layer findings are no
  longer normalized away before validation. Existing events without a stored raw body
  fall back to the parsed payload.

### Added

- `switchyard prune` removes settled events older than a cutoff, with `--dry-run` and
  an explicit `--include-dead-letters` option. Pending deliveries and replayable dead
  letters are retained by default.
- The worker writes a heartbeat. `/health` reports its age and returns 503 when the
  worker is missing or stale (`worker_stale_seconds`). A systemd deployment needs both
  units, as documented.
- Docker examples now mount the whole config directory, use the configured database
  path and pass `--port 8080` explicitly; the image exposes 8080.
- The dashboard and operator APIs support optional HTTP Basic auth via
  `admin_password_env`. `allowed_hosts` now restricts the `Host` header (loopback and
  `testserver` by default), and replay rejects a cross-origin `Origin` header. A missing
  password environment variable fails startup.
- Host allowlists apply to all routes; proxy deployments must name their public host.

### UI

- Dashboard loads use request sequence numbers, so a delayed reason or status filter
  response cannot replace the current rows, and a background refresh no longer drops a
  user-initiated load.
- DLQ rows preserve keyboard focus across refreshes. The detail view is a labelled,
  modal-style dialog: focus moves in, Tab is trapped, the page is inert, focus returns
  to the triggering row, and the drawer status is a live region.
- Replay now asks for confirmation naming the dead letter and destination.

### Project layer

- Added `scripts/verify.py` and documented one-command verification in `AGENTS.md`.

## [0.7.0] - 2026-12-16

### Reliability

- Delivery claims are fenced with a per-claim token; the worker claims one row at a
  time, renewing leases naturally, and completion, retry and dead-letter updates check
  the token so a stale claimant cannot overwrite a newer result.
- The worker drains continuously while full batches exist; `--once` drains the whole
  due queue instead of stopping after 50 rows.
- Schema creation and additive migrations run under one write lock with
  `PRAGMA user_version`; old databases get a one-time idempotent backfill of summary
  counts, errors and attempts. Concurrent startup is serialized.
- Dead letters now store the final error and attempt count; legacy rows are backfilled.
- Duplicate repair is atomic, returns the actual repair count, uses the stored event
  type and payload, and rejects changed event headers or bodies under the same delivery
  id.

### Validation and health

- Assay stage URLs are validated at startup. Assay responses must be real reports with
  integer counts and a groups list; permanent 4xx responses dead-letter immediately
  instead of retrying.
- `/health` is cheap again: it checks the schema and takes a short write lock, without a
  full `PRAGMA quick_check` on every request.
- Worker errors are contained per delivery and unexpected exceptions are retried.

### UI

- Dead-letter detail loads ignore stale responses and closing the drawer cancels the
  active load, so Replay cannot target a different letter than the one displayed.
- The drawer now shows the final error and attempt count.

### Project layer

- Added `AGENTS.md` and [docs/FINDINGS.md](docs/FINDINGS.md), and documented the current
  claim, migration and validation invariants.

## [0.6.2] - 2026-12-16

### Fixed

- A duplicate GitHub delivery repairs an accepted event that is missing route
  deliveries, without duplicating routes that already have a delivery row. The added
  rows still go through the normal claim and delivery path.

## [0.6.1] - 2026-12-16

### Fixed

- Dead letters created before 0.6.0 have their summary counts backfilled from the
  stored report during migration, so the lightweight `/dlq` list remains accurate.

## [0.6.0] - 2026-12-16

### Security

- Inbound webhook bodies are streamed through a hard byte cap before signature or JSON
  work, so a chunked request cannot force unbounded buffering.
- Destination URLs, header names and expanded header values are validated at startup;
  malformed URLs, non-ASCII values and env-injected CR/LF fail load instead of killing
  the worker.
- Replay requires `X-Requested-With: switchyard`, blocking cross-site form replay.
- Schema files are schema-checked at load and external `$ref` values are rejected;
  Assay's HTTP API cannot resolve them.

### Fixed

- The event and all route deliveries commit in one transaction; a failed or crashed
  ingest cannot leave a deduplicated event with missing work.
- Pending rows are leased with an atomic claim, so the serving background task and the
  worker cannot claim the same attempt; expired leases are recoverable.
- A per-delivery exception is dead-lettered/retried instead of terminating the worker.
- Replay consistently uses the stored destination and body, as the README promised.
- `/health` checks the schema, write lock and `quick_check`, not just `SELECT 1`.
- `/dlq` lists metadata and summary counts without payloads, bodies or reports; indexes
  cover event deliveries and reason-filtered dead letters.
- Route `Content-Type` overrides the default case-insensitively.

### Build

- The Docker image installs from `uv.lock`; CI pins the uv version.
- Added `jsonschema` for startup schema validation.

## [0.5.0] - 2026-12-16

### Added

- **Destination headers.** A route can set `headers`; values expand `${ENV}` at load
  time and a missing variable fails startup. Secrets stay in the environment and are
  not exposed by `/ui/routes`.
- `/health` now checks the SQLite connection and returns 503 when it is unavailable.
- SQLite access is serialized with a reentrant lock. FastAPI runs sync handlers and
  background tasks on multiple threads; sharing one connection without a lock was a
  real concurrency hazard.

### Documentation

- README documents headers, the environment expansion rule and the health check.
- `docs/MODULES.md` and the documentation gate stay in sync with the new helpers.

## [0.4.0] - 2026-12-16

### Fixed

- **A routing failure no longer poisons dedupe.** A transform that did not resolve
  returned 500 after the event had been stored, so GitHub's retry was answered as a
  duplicate with zero deliveries. Route bodies are now built before the event is stored;
  the failure leaves no event behind.
- **Ingest and replay no longer pull backoff rows forward.** `deliver_event` delivered
  every pending row for the event, including ones waiting on a retry. Rows with
  attempts and a future `next_attempt_at` are skipped; the worker owns them.
- `mark_dead` updates the delivery and inserts the dead letter in one transaction.
- Webhook bodies are capped by `max_body_bytes` (default 10 MiB) and oversized bodies
  return 413.
- Config now rejects empty assay schemas, a route with both `schema` and `schema_path`,
  and malformed transform expressions at load time.

### Added

- **DLQ reason filter** in the dashboard, `/dlq?reason=`, and `switchyard dlq --reason`.
- `switchyard dlq --json` and `switchyard events` for scripts and quick inspection.
- `Store.find_event` for the pre-insert duplicate check.
- `docs/MODULES.md`, a module-to-docs and tests map.

### Documentation

- Every module, class and function in `src/switchyard` now has a docstring; 81
  definitions in total. `tests/test_docs.py` enforces it.

## [0.3.0] - 2026-11-26

### Changed

- **New visual system.** The dashboard now matches the rest of the tooling: near-black
  forest night and warm parchment day, bronze as the only functional accent, a green
  aurora atmosphere, and serif display type.
- Masthead rebuilt with a monogram, an eyebrow label and a sun/moon toggle. The choice is
  applied before paint by an inline script, persisted in `localStorage`, and reflected in
  `<meta name="theme-color">`.
- Stats, panels, tables, pills, the filter and the dead-letter drawer restyled. Panels and
  stats rise in with a short stagger; `prefers-reduced-motion` disables it.

### Added

- Self-hosted variable fonts: Fraunces, Inter and JetBrains Mono, with their SIL Open
  Font License files, in `static/fonts`. No external asset or CDN.
- A `?theme=day` preview parameter and a `?still=1` capture mode that disables motion.

## [0.2.0] - 2026-11-26

### Added

- **Dashboard** at `/`, served by the same FastAPI process:
  - totals for events, delivered, pending and dead letters
  - loaded routes, recent events and latest deliveries with a status filter
  - dead-letter detail with the stored Assay report, delivery body and original payload
  - replay from the drawer, auto-refresh every five seconds
  - responsive dark and light themes, no build step and no external assets
- **Read-only UI endpoints:** `/ui/stats`, `/ui/events`, `/ui/deliveries`, `/ui/routes`.
  Page sizes are clamped, and the routes response never includes the webhook secret.
- Jinja2 templates and static assets ship in the package; the Docker image serves them
  without changes.

### Changed

- The service now mounts `/static` and renders `/` from a template.
- `jinja2` is a runtime dependency.

## [0.1.0] - 2026-11-24

First release: signed GitHub ingest with dedupe, YAML routing and transforms, SQLite
delivery queue with retries and backoff, dead letters, the Assay validation stage, CLI,
systemd units and Docker.
