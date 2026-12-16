# Switchyard module map

This is the bridge between the code and the long-form documentation. Every module,
class and function has a docstring. For setup and operations, read the
[README](../README.md); for deployment, read [deploy/README.md](../deploy/README.md).

| Module | Responsibility | Read next | Tests |
| --- | --- | --- | --- |
| `api.py` | Webhook ingest, dashboard routes and the DLQ API | README: Dashboard, How it works | `tests/test_api.py`, `tests/test_ui.py` |
| `cli.py` | `serve`, `worker`, `dlq`, `events`, `replay`, `routes` | README: Quick start | `tests/test_cli.py` |
| `config.py` | YAML route loading, validation and schema resolution | README: The route file | `tests/test_config.py` |
| `security.py` | HMAC-SHA256 signature creation and constant-time verification | README: Ingest | `tests/test_security.py` |
| `routing.py` | Event/action matching and transform bodies | README: Routing | `tests/test_routing.py` |
| `store.py` | SQLite events, delivery queue and dead letters | README: Delivery and the DLQ | `tests/test_store.py` |
| `delivery.py` | Validate with Assay, POST, backoff, dead-letter and replay | README: Delivery and the DLQ | `tests/test_delivery.py` |
| `validator.py` | Assay HTTP client and severity threshold | README: The Assay stage | `tests/test_delivery.py` |
| `templates/`, `static/` | Dashboard shell, stylesheet, script and fonts | README: Dashboard | `tests/test_ui.py` |

## Related documents

- [README](../README.md): setup, the route file, delivery semantics and the dashboard.
- [deploy/README.md](../deploy/README.md): systemd units, directories, reverse proxy and backup.
- [CHANGELOG.md](../CHANGELOG.md): user-visible changes by version.

## Adding code

- Give new modules, classes and functions a docstring; `tests/test_docs.py` enforces it.
- Add the module to this table and link it from the README where it belongs.
- Add a test that fails without the change, then run `uv run pytest`,
  `uv run ruff check .` and `uv run mypy`.
