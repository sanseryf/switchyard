"""Command line: serve the webhook, run the retry worker, inspect and replay the DLQ."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import NoReturn

import typer

from . import __version__
from .config import Config, ConfigError, load_config
from .delivery import Dispatcher
from .store import ReplayConflict, Store

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Signed webhook ingest, routing, reliable delivery and a self-explaining DLQ.",
)


def _load(path: Path) -> Config:
    """Load the route file, exiting 3 on ConfigError."""
    try:
        return load_config(path)
    except ConfigError as exc:
        _fail(str(exc))


def _fail(message: str) -> NoReturn:
    """Print an error and exit 3."""
    typer.secho(f"switchyard: {message}", fg="red", err=True)
    raise typer.Exit(3)


def _version_callback(value: bool) -> None:
    """Print the version and exit when --version is set."""
    if value:
        typer.echo(f"switchyard {__version__}")
        raise typer.Exit()


@app.callback()
def _root(
    version: bool = typer.Option(False, "--version", callback=_version_callback, is_eager=True),
) -> None:
    """Webhook routing with a dead-letter queue that carries why."""


@app.command()
def serve(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
    host: str = typer.Option("127.0.0.1"),
    port: int = typer.Option(8000),
) -> None:
    """Serve the webhook endpoint and DLQ API."""
    import uvicorn

    from .api import create_app

    uvicorn.run(create_app(_load(config)), host=host, port=port)


@app.command()
def worker(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
    once: bool = typer.Option(False, "--once", help="Drain due deliveries and exit."),
) -> None:
    """Retry pending deliveries; run it continuously or from cron with --once."""
    settings = _load(config)
    with Store(settings.database) as store:
        dispatcher = Dispatcher(
            settings,
            store,
            on_result=lambda row: typer.echo(json.dumps(row, sort_keys=True)),
        )
        while True:
            store.heartbeat(time.time())
            counts = dispatcher.deliver_pending()
            store.heartbeat(time.time())
            if any(counts.values()):
                typer.echo(json.dumps(counts, sort_keys=True))
            if once:
                if not any(counts.values()):
                    break
                continue
            if not any(counts.values()):
                time.sleep(settings.poll_interval_seconds)


@app.command("dlq")
def dlq(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
    limit: int = typer.Option(20, min=1, max=500),
    reason: str | None = typer.Option(None, "--reason", help="Only show this dead-letter reason."),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """List dead letters; the report column says why a payload never shipped."""
    settings = _load(config)
    with Store(settings.database) as store:
        letters = store.dead_letters(limit, reason)
    if as_json:
        typer.echo(json.dumps(letters, indent=2, ensure_ascii=False))
        return
    if not letters:
        typer.echo("no dead letters")
        return
    for letter in letters:
        report = letter["report"] or {}
        groups = len(report.get("groups", []))
        errors = report.get("errors", 0)
        suffix = (
            f" · assay: {groups} group{'' if groups == 1 else 's'}, "
            f"{errors} error{'' if errors == 1 else 's'}"
            if report
            else ""
        )
        typer.echo(
            f"#{letter['id']}  {letter['reason']:<12} {letter['route_id']:<20} "
            f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(letter['created_at']))}{suffix}"
        )


@app.command()
def prune(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
    older_than_days: int = typer.Option(30, "--older-than-days", min=1),
    include_dead_letters: bool = typer.Option(
        False,
        "--include-dead-letters",
        help="Also delete dead letters (and their events) older than the cutoff.",
    ),
    dry_run: bool = typer.Option(False, "--dry-run", help="Report counts without deleting."),
) -> None:
    """Prune settled events older than a cutoff; pending and dead letters are kept."""
    settings = _load(config)
    cutoff = time.time() - older_than_days * 86400
    with Store(settings.database) as store:
        counts = store.prune(
            older_than=cutoff,
            include_dead_letters=include_dead_letters,
            dry_run=dry_run,
        )
    typer.echo(json.dumps(counts, sort_keys=True))


@app.command()
def replay(
    dead_id: int = typer.Argument(..., help="Dead letter id"),
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
    idempotency_key: str | None = typer.Option(
        None,
        "--idempotency-key",
        help="Reusing this key for the same dead letter returns the existing delivery.",
    ),
) -> None:
    """Queue a dead letter's payload again and attempt it immediately."""
    settings = _load(config)
    with Store(settings.database) as store:
        dead = store.dead_letter(dead_id)
        if dead is None:
            _fail(f"dead letter {dead_id} not found")
        try:
            result = store.replay_event(
                dead_id,
                now=time.time(),
                idempotency_key=idempotency_key,
            )
        except ReplayConflict:
            _fail("idempotency key was already used for a different dead letter")
        if result is None:
            _fail(f"dead letter {dead_id} not found")
        delivery_id, duplicate = result
        counts: dict[str, int] = {}
        if not duplicate:
            dispatcher = Dispatcher(settings, store)
            counts = dispatcher.deliver_event(dead["event_id"])
    typer.echo(
        json.dumps({"delivery_id": delivery_id, "duplicate": duplicate, **counts}, sort_keys=True)
    )


@app.command()
def events(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
    limit: int = typer.Option(20, min=1, max=500),
    as_json: bool = typer.Option(False, "--json", help="Print the rows as JSON."),
) -> None:
    """List recent events with their delivery counts."""
    settings = _load(config)
    with Store(settings.database) as store:
        rows = store.recent_events(limit)
    if as_json:
        typer.echo(json.dumps(rows, indent=2, ensure_ascii=False))
        return
    if not rows:
        typer.echo("no events")
        return
    for row in rows:
        typer.echo(
            f"#{row['id']}  {row['event']:<16} {row['delivery']:<24} "
            f"routes={row['routes']} delivered={row['delivered']} "
            f"pending={row['pending']} dead={row['dead']}"
        )


@app.command()
def routes(
    config: Path = typer.Option(..., "--config", "-c", exists=True, dir_okay=False),
) -> None:
    """Show the loaded routes and where they deliver."""
    for route in _load(config).routes:
        validate = "assay" if route.assay else "-"
        typer.echo(
            f"{route.id:<20} {route.event:<12} {route.action or '*':<12} "
            f"{route.destination}  [{validate}]"
        )


def main() -> None:
    """Console-script entry point."""
    app(prog_name="switchyard")


if __name__ == "__main__":  # pragma: no cover
    main()
