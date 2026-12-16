"""Delivery: at-least-once with capped exponential backoff, and a DLQ that explains why.

A delivery fails in two very different ways, and the dead letter records which:

* **validation**: Assay rejected the payload. Retrying cannot help, so it is dead on
  the first attempt and the grouped report is attached. This is the M8 contract.
* **delivery / assay-error**: the destination or Assay was unreachable or returned an
  error. The delivery is retried, then dead-lettered with the last error.
"""

from __future__ import annotations

import json
import time
from collections import Counter
from collections.abc import Callable
from typing import Any

import httpx

from .config import Config, Route
from .routing import RoutingError, build_body
from .store import Store
from .validator import AssayError, AssayPermanentError, AssayValidator

MAX_BACKOFF_SECONDS = 300.0

Counts = dict[str, int]


class Dispatcher:
    """Deliver pending rows, validate with Assay, retry and dead-letter."""

    def __init__(
        self,
        config: Config,
        store: Store,
        *,
        validator: AssayValidator | None = None,
        transport: httpx.BaseTransport | None = None,
        clock: Callable[[], float] = time.time,
        on_result: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        """Create a dispatcher with HTTP clients, validator, clock and result sink."""
        self.config = config
        self.store = store
        self.validator = validator or AssayValidator(transport=transport)
        self._client = httpx.Client(transport=transport)
        self._clock = clock
        self._on_result = on_result

    # ------------------------------------------------------------------ public

    def now(self) -> float:
        """Return the dispatcher clock, so ingest and delivery use one time base."""
        return self._clock()

    def deliver_pending(self, limit: int = 50) -> Counts:
        """Lease and attempt due deliveries one at a time, refreshing the lease."""
        counts: Counter[str] = Counter()
        for _ in range(max(0, limit)):
            rows = self.store.claim_due(self._clock(), limit=1)
            if not rows:
                break
            delivery = rows[0]
            result = self._safe_deliver(delivery)
            counts[result] += 1
            self._emit(delivery, result)
        return dict(counts)

    def deliver_event(self, event_id: int) -> Counts:
        """Deliver only the due pending rows for an event, one lease at a time.

        Called by the ingest background task and by replay. The row claim keeps the
        serving process and the worker from delivering the same attempt.
        """
        counts: Counter[str] = Counter()
        while True:
            rows = self.store.claim_event(event_id, self._clock(), limit=1)
            if not rows:
                break
            delivery = rows[0]
            result = self._safe_deliver(delivery)
            counts[result] += 1
            self._emit(delivery, result)
        return dict(counts)

    # ------------------------------------------------------------------ internals

    def _safe_deliver(self, delivery: dict[str, Any]) -> str:
        """Keep one bad row from killing the worker loop."""
        try:
            return self._deliver(delivery)
        except Exception as exc:
            route = self._route(delivery["route_id"])
            if route is None:
                return (
                    "dead"
                    if self._dead(delivery, "route", "route is no longer configured")
                    else "stale"
                )
            return self._retry(
                delivery,
                route,
                f"unexpected delivery error: {exc}",
                reason="delivery",
            )

    def _emit(self, delivery: dict[str, Any], result: str) -> None:
        """Pass one delivery outcome to the optional structured log sink."""
        if self._on_result is None:
            return
        self._on_result(
            {
                "delivery_id": delivery["id"],
                "event_id": delivery["event_id"],
                "route_id": delivery["route_id"],
                "result": result,
            }
        )

    def _deliver(self, delivery: dict[str, Any]) -> str:
        """Validate, deliver and classify one delivery."""
        route = self._route(delivery["route_id"])
        if route is None:
            return (
                "dead"
                if self._dead(delivery, "route", "route is no longer configured")
                else "stale"
            )

        payload = json.loads(delivery["payload"])
        if route.assay is not None:
            try:
                report = self.validator.validate(
                    route.assay,
                    payload,
                    raw=delivery.get("event_raw"),
                )
            except AssayPermanentError as exc:
                dead = self._dead(delivery, "assay-error", str(exc), attempts=0)
                return "dead" if dead else "stale"
            except AssayError as exc:
                return self._retry(delivery, route, str(exc), reason="assay-error")
            if self.validator.should_fail(route.assay, report):
                dead = self._dead(
                    delivery,
                    "validation",
                    "assay rejected the payload",
                    report=report,
                    attempts=0,
                )
                return "dead" if dead else "stale"

        try:
            headers = {"content-type": "application/json"}
            if route.headers:
                # HTTP header names are case-insensitive; normalizing here lets a
                # route override Content-Type instead of sending two headers.
                for name, value in route.headers.items():
                    headers[name.lower()] = value
            response = self._client.post(
                delivery["destination"],
                content=delivery["body"],
                headers=headers,
                timeout=route.timeout_seconds,
            )
        except httpx.HTTPError as exc:
            return self._retry(
                delivery, route, f"destination unreachable: {exc}", reason="delivery"
            )

        if 200 <= response.status_code < 300:
            if self.store.mark_delivered(delivery["id"], claim_token=delivery.get("claim_token")):
                return "delivered"
            return "stale"
        return self._retry(
            delivery, route, f"destination returned HTTP {response.status_code}", reason="delivery"
        )

    def _retry(
        self,
        delivery: dict[str, Any],
        route: Route,
        error: str,
        *,
        reason: str,
    ) -> str:
        """Increment attempts and either reschedule or dead-letter."""
        attempts = int(delivery["attempts"]) + 1
        if attempts > route.retries:
            dead = self._dead(delivery, reason, error, attempts=attempts)
            return "dead" if dead else "stale"
        delay = min(MAX_BACKOFF_SECONDS, self.config.backoff_seconds * 2 ** (attempts - 1))
        if self.store.reschedule(
            delivery["id"],
            attempts=attempts,
            next_attempt_at=self._clock() + delay,
            error=error,
            claim_token=delivery.get("claim_token"),
        ):
            return "retried"
        return "stale"

    def _dead(
        self,
        delivery: dict[str, Any],
        reason: str,
        error: str,
        *,
        report: dict[str, Any] | None = None,
        attempts: int | None = None,
    ) -> bool:
        """Write a dead letter with its reason and report if the claim is still owned."""
        dead_id = self.store.mark_dead(
            delivery,
            reason=reason,
            error=error,
            report=report,
            attempts=attempts,
            claim_token=delivery.get("claim_token"),
            now=self._clock(),
        )
        return dead_id is not None

    def _route(self, route_id: str) -> Route | None:
        """Return the current route for a delivery's route_id."""
        return next((route for route in self.config.routes if route.id == route_id), None)


def delivery_body(route: Route, event: str, delivery: str, payload: dict[str, Any]) -> str:
    """Exposed for the ingest API and tests."""
    try:
        return build_body(route, event, delivery, payload)
    except RoutingError as exc:
        raise ValueError(str(exc)) from exc
