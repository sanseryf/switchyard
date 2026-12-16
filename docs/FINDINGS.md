# Switchyard findings ledger

This ledger is the durable record of review findings. New reviews add IDs and evidence;
fixed items keep their ID and move to Fixed so they are not re-reported without a
regression. Current release: 0.10.0.

## Fixed in 0.10.0

| ID | Severity | Finding | Evidence / regression test |
| --- | --- | --- | --- |
| SW-015 | Medium | No operator event/delivery lookup, paging, explicit resend, or rejected-webhook diagnostics. | `/ui/lookup` with paging, lookup panel with resend, `/deliveries/{id}/resend`, `/ui/rejections` and per-reason counters shown in stats. `tests/test_store.py`, `tests/test_api.py`, browser smoke. |

## Fixed in 0.7.0

| ID | Severity | Finding | Evidence / regression test |
| --- | --- | --- | --- |
| SW-001 | High | Lease expiry allowed a stale claimant to overwrite a newer delivery or dead-letter it. | Claims carry a `claim_token`; completion/retry/dead-letter updates require the current token. One-row claims and immediate worker drains keep leases fresh. `tests/test_store.py`, `tests/test_delivery.py`. |
| SW-002 | High | Concurrent startups raced on schema ALTERs; 0.6.0 databases never backfilled summary counts. | Startup creates schema and runs additive migrations under one write lock using `PRAGMA user_version`; counts/errors/attempts are backfilled for old rows. `tests/test_store.py`. |
| SW-003 | High | Assay validation failed open: any 200 JSON passed, and invalid Assay URLs were accepted. | Assay URL is http(s); reports must have integer `errors`/`warnings` and a `groups` list; permanent 4xx responses dead-letter immediately. `tests/test_delivery.py`, `tests/test_config.py`. |
| SW-004 | High | Duplicate repair was non-atomic, reported zero deliveries, and accepted a changed GitHub event header under the same delivery ID. | Repair runs under a write transaction, returns the actual repair count, rejects changed event/payload, and routes with the stored event/payload. `tests/test_api.py`, `tests/test_store.py`. |
| SW-005 | Medium | `/health` used an O(database) `quick_check` while holding the store lock. | Health now checks the schema and takes a short write lock; deep integrity checks belong in an explicit maintenance/doctor action. `tests/test_api.py`. |
| SW-006 | High | A 50-row batch was leased under one 300 s lease, causing duplicate sends during slow passes; worker slept after every 50. | Dispatcher claims one row at a time; worker loops immediately while work remains; `--once` drains the due queue. `tests/test_store.py`, `tests/test_delivery.py`. |
| SW-007 | Medium | Dead letters omitted the final error and undercounted attempts. | Dead letters store `error` and final `attempts`; old rows are backfilled from their deliveries. `tests/test_store.py`. |
| SW-008 | Medium | Destination headers after env expansion could bypass validation; malformed destinations could crash the worker. | URL and expanded-header validation; per-delivery exceptions retried/dead-lettered instead of killing the worker. `tests/test_config.py`, `tests/test_delivery.py`. |
| SW-017 | Medium | A delayed DLQ detail response could replace the currently open letter, so Replay acted on a different ID; the drawer hid the final error and attempts. | Detail loads carry a request token and stale responses are ignored; closing cancels the current request; drawer shows error and attempts. |

## Fixed in 0.8.0

| ID | Severity | Finding | Evidence / regression test |
| --- | --- | --- | --- |
| SW-009 | High | Assay validation received a re-serialized object, so duplicate keys/BOM/syntax findings were lost. | Events store `raw`; claims attach it; Assay validation posts to `/assay/batch` `texts` and falls back to parsed payload for old events. `tests/test_api.py`. |
| SW-012 | High | Missing Host/Origin validation and authentication; DNS rebinding could expose payloads/replay. | `allowed_hosts` allowlist (loopback/testserver by default), optional HTTP Basic auth with fail-closed missing env, and same-origin replay check. `tests/test_api.py`. |
| SW-014 | Medium | Reason/status filters could render the previous filter's rows; refresh dropped focus and the drawer lacked dialog semantics. | Dashboard and delivery request sequence numbers, focus restoration on DLQ rows, dialog role/aria-modal/label, inert page, Tab trap and live drawer status. `tests/test_ui.py`. |
| SW-011 | Medium | No retention/archival or worker heartbeat; database grew without bound and `/health` stayed green when the worker stopped. | `prune` CLI with dry-run and optional dead-letter deletion; worker heartbeat; `/health` returns 503 for a missing/stale worker. `tests/test_store.py`, `tests/test_api.py`, `tests/test_cli.py`. |
| SW-013 | Medium | Deployment docs needed an installable systemd path, schema placement, Docker port fix and volume layout. | Docker examples mount the config directory, use the configured database path and pass `--port 8080`; image exposes 8080; systemd and health docs updated. |
| SW-010 | Medium | Route removal/rename stranding and retired-route replay needed an explicit contract. | Documented route lifecycle; removed/renamed routes dead-letter pending deliveries with `reason: route`; replay stays dead until the route id is restored; queued destinations remain stored. `tests/test_delivery.py`. |

## Fixed in 0.9.0

| ID | Severity | Finding | Evidence / regression test |
| --- | --- | --- | --- |
| SW-016 | Low | Replay had no durable resolution state and was not idempotent; the original dead letter did not show later replay outcomes. | Replay records and delivery status are stored; `Idempotency-Key` returns the existing delivery for the same dead letter and conflicts for another; drawer shows replay history. `tests/test_api.py`. |
| SW-018 | Medium | The dashboard had no browser test in CI, so focus, dialog, and filter races were only probed manually. | CI browser job starts the real server and worker, creates a real dead letter, and checks focus retention, dialog semantics, inert background and replay history. `browser/smoke.mjs`. |

## Open

No open items at 0.10.0. New findings will be added here with an ID.

## Review protocol

1. Read this file before reviewing. Do not re-report a fixed ID without a reproduction.
2. Put probes and full reports under the workspace `_scratch/` directory.
3. Add new findings with severity, file:line, evidence, recommendation, confidence and
   effort. Update status when a fix ships.
