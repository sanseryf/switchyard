# Switchyard agent instructions

This repository is Switchyard, a signed GitHub webhook router with dedupe, reliable
delivery, a SQLite queue and a self-explaining DLQ. Assay is its sibling service in
`../assay`.

## Commands

```powershell
uv sync --extra dev
uv run python scripts/verify.py
```

`scripts/verify.py` runs formatting, lint, strict mypy and the test suite from any
shell. The individual commands are `uv run ruff format --check .`, `uv run ruff check .`,
`uv run mypy` and `uv run pytest`.

- Tests use mocked HTTP transports and a fixed clock. Never call live GitHub, Jira,
  Assay or destinations from tests.
- `Dockerfile` installs from `uv.lock`; CI pins uv and GitHub Actions. Do not replace
  that with an unpinned `pip install .`.
- Release only when the full suite, format, lint, mypy and Docker build are clean and
  README/deploy docs, changelog and version metadata agree.

## Invariants and landmines

- Ingest accepts an event and all its route deliveries in one transaction. A GitHub
  retry must not lose work; duplicate repair must use the stored event type and payload.
- Every delivery attempt is claimed with a lease and a `claim_token`. Completion,
  retry and dead-letter writes must check the token. Never bypass the claim guard.
- Delivery is at-least-once. Destinations dedupe on the stable `delivery` id. Keep the
  README limitation truthful.
- Schema upgrades run under one write lock using `PRAGMA user_version`. New columns
  need an idempotent migration plus old-schema and concurrent-startup tests.
- `/health` must be cheap. It checks the schema, a short write lock and the retry worker
  heartbeat; do not put `PRAGMA quick_check` in the hot path. A serving process alone is
  not healthy without the worker.
- Retention must keep pending deliveries and replayable dead letters unless the explicit
  include-dead option is set; prune runs in one transaction per selected event.
- Assay validation is fail-closed: only a well-formed Assay report with integer
  `errors`, `warnings` and a `groups` list can pass. Invalid 4xx responses are permanent.
- New events store the raw signed body and validate through Assay's batch `texts` path;
  older events without raw bytes fall back to the parsed payload.
- Replay uses the stored destination and body; changing a route must not silently
  redirect old dead letters. Replay requires `X-Requested-With: switchyard` and records
  durable replay history; an idempotency key must return the same delivery for the same
  dead letter and conflict for a different one.
- The dashboard has no built-in authentication unless `admin_password_env` is configured.
  `allowed_hosts` restricts `Host` (loopback and `testserver` by default), and replay
  requires `X-Requested-With: switchyard` plus a same-origin `Origin` when present.
  Never expose credentials through `/ui/routes`.
- Do not commit secrets, tokens or production infrastructure values.

## Review and implementation protocol

- Read [docs/FINDINGS.md](docs/FINDINGS.md) before a new review. Findings have IDs and
  statuses; do not re-report fixed items without a regression reproduction.
- Review mode is read-only for tracked files. Put probes and generated data under the
  workspace `_scratch/` directory. Implementation mode changes one issue-sized area at
  a time and adds a regression test.
- Report findings with file:line evidence, a concrete failure mode, a suggested fix,
  confidence and effort. Prefer measured evidence over speculation.
- Keep the README's guarantees, `docs/MODULES.md`, CHANGELOG and version numbers in sync
  with the code.
