"""HTTP surface: the GitHub webhook, DLQ inspection and replay.

Ingest is synchronous about acceptance (signature, dedupe, routing, persistence) and
asynchronous about delivery: the background task makes the first attempt, the worker
handles retries.
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import Response

from . import __version__
from .config import Config
from .delivery import Dispatcher
from .routing import RoutingError, build_body, matching_routes
from .security import verify_signature
from .store import ReplayConflict, Store

PACKAGE_DIR = Path(__file__).parent
DELIVERY_STATUSES = {"pending", "delivered", "dead"}


def create_app(
    config: Config,
    *,
    store: Store | None = None,
    dispatcher: Dispatcher | None = None,
    secret: str | None = None,
) -> FastAPI:
    """Build the FastAPI app for ingest, dashboard, DLQ and replay."""
    database = store or Store(config.database)
    dispatch = dispatcher or Dispatcher(config, database)
    webhook_secret = secret if secret is not None else os.environ.get(config.secret_env, "")
    admin_password = (
        os.environ.get(config.admin_password_env, "") if config.admin_password_env else None
    )
    if config.admin_password_env and not admin_password:
        raise RuntimeError(
            f"admin password environment variable {config.admin_password_env!r} is empty"
        )
    templates = Jinja2Templates(directory=str(PACKAGE_DIR / "templates"))

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Close the store when the app shuts down."""
        yield
        database.close()

    app = FastAPI(title="Switchyard", version=__version__, lifespan=lifespan)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(config.allowed_hosts))
    app.mount("/static", StaticFiles(directory=str(PACKAGE_DIR / "static")), name="static")

    if admin_password is not None:

        @app.middleware("http")
        async def admin_auth(
            request: Request,
            call_next: Callable[[Request], Awaitable[Response]],
        ) -> Response:
            """Require HTTP Basic auth for the dashboard and operator APIs."""
            path = request.url.path
            if path == "/health" or path.startswith("/static/") or path.startswith("/webhooks/"):
                return await call_next(request)
            if not _basic_auth_ok(
                request.headers.get("authorization", ""),
                config.admin_username,
                admin_password,
            ):
                return JSONResponse(
                    {"detail": "authentication required"},
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="Switchyard"'},
                )
            return await call_next(request)

    @app.get("/", response_class=HTMLResponse)
    def dashboard(request: Request) -> HTMLResponse:
        """Serve the delivery and dead-letter dashboard."""
        return templates.TemplateResponse(
            request,
            "dashboard.html",
            {
                "version": __version__,
                "routes": len(config.routes),
            },
        )

    @app.get("/health")
    def health() -> Any:
        """Report process health, worker liveness and version."""
        try:
            database.ping()
            beat = database.worker_heartbeat()
        except sqlite3.Error as exc:
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        now = dispatch.now()
        age = None if beat is None else max(0.0, now - beat)
        stale = age is None or age > config.worker_stale_seconds
        payload = {
            "status": "degraded" if stale else "ok",
            "version": __version__,
            "worker": {
                "stale": stale,
                "last_seen": beat,
                "age_seconds": round(age, 3) if age is not None else None,
            },
        }
        if stale:
            return JSONResponse(status_code=503, content=payload)
        return payload

    @app.get("/ui/stats")
    def ui_stats() -> dict[str, Any]:
        """Return dashboard totals."""
        return database.stats()

    @app.get("/ui/events")
    def ui_events(limit: int = 25) -> dict[str, Any]:
        """Return recent events with delivery counts."""
        return {"events": database.recent_events(_limit(limit))}

    @app.get("/ui/deliveries")
    def ui_deliveries(limit: int = 25, status: str | None = None) -> dict[str, Any]:
        """Return recent deliveries, optionally filtered by status."""
        if status is not None and status not in DELIVERY_STATUSES:
            raise HTTPException(status_code=400, detail="unknown delivery status")
        return {"deliveries": database.recent_deliveries(_limit(limit), status)}

    @app.get("/ui/lookup")
    def ui_lookup(q: str = "", limit: int = 20, offset: int = 0) -> dict[str, Any]:
        """Search events, deliveries and dead letters by id or identifier."""
        if not q.strip():
            return {
                "query": "",
                "limit": _limit(limit),
                "offset": max(0, offset),
                "events": [],
                "deliveries": [],
                "dead_letters": [],
                "has_more": {"events": False, "deliveries": False, "dead_letters": False},
            }
        return database.lookup(q.strip(), limit=_limit(limit), offset=max(0, offset))

    @app.get("/ui/rejections")
    def ui_rejections() -> dict[str, Any]:
        """Return rejected-webhook totals and counts by reason."""
        return database.rejection_counts()

    @app.get("/ui/routes")
    def ui_routes() -> dict[str, Any]:
        """Return the loaded routes without secret values."""
        return {
            "routes": [
                {
                    "id": route.id,
                    "event": route.event,
                    "action": route.action,
                    "destination": route.destination,
                    "retries": route.retries,
                    "validates_with_assay": route.assay is not None,
                }
                for route in config.routes
            ]
        }

    @app.post("/webhooks/github", status_code=202)
    async def github_webhook(request: Request, background: BackgroundTasks) -> JSONResponse:
        """Verify, dedupe, route and persist a GitHub webhook."""
        if not webhook_secret:
            database.reject("unconfigured", now=dispatch.now())
            raise HTTPException(
                status_code=503,
                detail=f"webhook secret is not configured (set {config.secret_env})",
            )
        body = await _read_capped_body(request, config.max_body_bytes)
        signature = request.headers.get("X-Hub-Signature-256")
        if not verify_signature(webhook_secret, body, signature):
            database.reject("signature", now=dispatch.now())
            raise HTTPException(status_code=401, detail="invalid signature")
        delivery = request.headers.get("X-GitHub-Delivery")
        if not delivery:
            database.reject("missing-delivery", now=dispatch.now())
            raise HTTPException(status_code=400, detail="missing X-GitHub-Delivery")
        try:
            raw_body = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            database.reject("invalid-json", now=dispatch.now())
            raise HTTPException(status_code=400, detail="payload is not UTF-8 JSON") from exc
        try:
            payload = json.loads(raw_body.lstrip("\ufeff"))
        except json.JSONDecodeError as exc:
            database.reject("invalid-json", now=dispatch.now())
            raise HTTPException(status_code=400, detail="payload is not valid JSON") from exc
        if not isinstance(payload, dict):
            database.reject("invalid-json", now=dispatch.now())
            raise HTTPException(status_code=400, detail="payload must be a JSON object")

        existing = database.find_event(delivery)
        event = request.headers.get("X-GitHub-Event", "unknown")
        stored = database.event(existing) if existing is not None else None
        if stored is not None:
            if stored["event"] != event:
                raise HTTPException(
                    status_code=409,
                    detail="delivery id was already accepted for a different event",
                )
            stored_payload = json.loads(stored["payload"])
            if stored_payload != payload:
                raise HTTPException(
                    status_code=409,
                    detail="delivery id was already accepted with a different payload",
                )
            route_event = str(stored["event"])
            route_payload = stored_payload
        else:
            route_event = event
            route_payload = payload
        routes = matching_routes(config, route_event, route_payload)
        prepared: list[tuple[str, str, str]] = []
        for route in routes:
            try:
                body_text = build_body(route, route_event, delivery, route_payload)
            except RoutingError as exc:
                # An already accepted event must still answer as a duplicate even if
                # the route config broke later; a new event must not be swallowed.
                if existing is not None:
                    return _duplicate_response(existing)
                raise HTTPException(status_code=500, detail=str(exc)) from exc
            prepared.append((route.id, route.destination, body_text))

        if existing is not None:
            repaired = database.add_missing_deliveries(
                existing,
                prepared,
                payload=route_payload,
                now=dispatch.now(),
            )
            if repaired:
                background.add_task(dispatch.deliver_event, existing)
            return _duplicate_response(existing, deliveries=repaired)

        event_id, duplicate = database.add_event_with_deliveries(
            delivery,
            route_event,
            route_payload,
            prepared,
            now=dispatch.now(),
            raw_body=raw_body,
        )
        if duplicate:
            return _duplicate_response(event_id)
        if prepared:
            background.add_task(dispatch.deliver_event, event_id)
        return JSONResponse(
            status_code=202,
            content={"duplicate": False, "event_id": event_id, "deliveries": len(prepared)},
        )

    @app.get("/events/{event_id}")
    def show_event(event_id: int) -> dict[str, Any]:
        """Return one event with its payload decoded."""
        event = database.event(event_id)
        if event is None:
            raise HTTPException(status_code=404, detail="event not found")
        event["payload"] = json.loads(event["payload"])
        return event

    @app.get("/dlq")
    def list_dead_letters(limit: int = 50, reason: str | None = None) -> dict[str, Any]:
        """Return lightweight dead-letter rows, optionally filtered by reason."""
        return {"dead_letters": database.dead_letter_summaries(_limit(limit), reason)}

    @app.get("/dlq/{dead_id}")
    def show_dead_letter(dead_id: int) -> dict[str, Any]:
        """Return one dead letter with its parsed report and replay history."""
        dead = database.dead_letter(dead_id)
        if dead is None:
            raise HTTPException(status_code=404, detail="dead letter not found")
        dead["replays"] = database.replays(dead_id)
        return dead

    @app.post("/deliveries/{delivery_id}/resend", status_code=202)
    def resend_delivery(
        delivery_id: int,
        request: Request,
        background: BackgroundTasks,
    ) -> dict[str, Any]:
        """Create a fresh delivery from a stored delivery's destination and body."""
        if request.headers.get("X-Requested-With") != "switchyard":
            raise HTTPException(
                status_code=403,
                detail="resend requires the X-Requested-With: switchyard header",
            )
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
            raise HTTPException(status_code=403, detail="resend requires a same-origin request")
        delivery = database.delivery(delivery_id)
        if delivery is None:
            raise HTTPException(status_code=404, detail="delivery not found")
        new_delivery = database.resend(delivery_id, now=dispatch.now())
        if new_delivery is None:
            raise HTTPException(status_code=404, detail="delivery not found")
        background.add_task(dispatch.deliver_event, delivery["event_id"])
        return {
            "resent": True,
            "event_id": delivery["event_id"],
            "delivery_id": new_delivery,
        }

    @app.post("/dlq/{dead_id}/replay", status_code=202)
    def replay(
        dead_id: int,
        request: Request,
        background: BackgroundTasks,
    ) -> dict[str, Any]:
        """Queue a dead letter again and attempt delivery."""
        if request.headers.get("X-Requested-With") != "switchyard":
            raise HTTPException(
                status_code=403,
                detail="replay requires the X-Requested-With: switchyard header",
            )
        origin = request.headers.get("origin")
        if origin and urlsplit(origin).netloc != request.headers.get("host", ""):
            raise HTTPException(status_code=403, detail="replay requires a same-origin request")
        dead = database.dead_letter(dead_id)
        if dead is None:
            raise HTTPException(status_code=404, detail="dead letter not found")
        try:
            result = database.replay_event(
                dead_id,
                now=dispatch.now(),
                idempotency_key=request.headers.get("Idempotency-Key"),
            )
        except ReplayConflict as exc:
            raise HTTPException(
                status_code=409,
                detail="Idempotency-Key was already used for a different dead letter",
            ) from exc
        if result is None:
            raise HTTPException(status_code=404, detail="dead letter not found")
        new_delivery, duplicate = result
        if not duplicate:
            background.add_task(dispatch.deliver_event, dead["event_id"])
        return {
            "replayed": True,
            "duplicate": duplicate,
            "event_id": dead["event_id"],
            "delivery_id": new_delivery,
        }

    return app


def _limit(value: int) -> int:
    """Clamp a dashboard page size so a query string cannot ask for everything."""
    return max(1, min(int(value), 200))


def _basic_auth_ok(header: str, username: str, password: str) -> bool:
    """Validate an HTTP Basic header in constant time."""
    if not header.startswith("Basic "):
        return False
    try:
        decoded = base64.b64decode(header[6:], validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        return False
    supplied_user, separator, supplied_password = decoded.partition(":")
    return (
        separator == ":"
        and hmac.compare_digest(supplied_user, username)
        and hmac.compare_digest(supplied_password, password)
    )


async def _read_capped_body(request: Request, max_bytes: int) -> bytes:
    """Read a request body with a hard byte cap before JSON parsing or HMAC work."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            raise HTTPException(status_code=413, detail=f"body exceeds {max_bytes:,} bytes")
        chunks.append(chunk)
    return b"".join(chunks)


def _duplicate_response(event_id: int, *, deliveries: int = 0) -> JSONResponse:
    """The idempotent answer GitHub expects when a delivery id is replayed."""
    return JSONResponse(
        status_code=200,
        content={"duplicate": True, "event_id": event_id, "deliveries": deliveries},
    )
