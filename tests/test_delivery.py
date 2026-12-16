"""Delivery: success, retries with backoff, DLQ on exhaustion, and Assay rejection."""

from __future__ import annotations

import json
from pathlib import Path

import httpx

from conftest import make_config, push_payload, sink_response, transport
from switchyard.config import Route
from switchyard.delivery import Dispatcher
from switchyard.routing import build_body
from switchyard.store import Store


def queue(store: Store, config, *, delivery: str = "d-1") -> tuple[int, int]:
    payload = push_payload()
    event_id, _ = store.add_event(delivery, "push", payload)
    route = config.routes[0]
    body = build_body(route, "push", delivery, payload)
    delivery_id = store.add_delivery(
        event_id, route.id, route.destination, body, payload, now=1000.0
    )
    return event_id, delivery_id


def build(tmp_path: Path, handler, clock, config=None):
    cfg = config or make_config(tmp_path)
    store = Store(cfg.database)
    dispatcher = Dispatcher(cfg, store, transport=transport(handler), clock=clock)
    return cfg, store, dispatcher


def test_successful_delivery_posts_the_body(tmp_path: Path, clock) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return sink_response()

    cfg, store, dispatcher = build(tmp_path, handler, clock)
    queue(store, cfg)
    counts = dispatcher.deliver_pending()
    assert counts == {"delivered": 1}
    assert len(seen) == 1
    assert json.loads(seen[0].content)["event"] == "push"
    assert seen[0].headers["content-type"] == "application/json"


def test_a_failure_is_retried_after_backoff(tmp_path: Path, clock) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return sink_response() if calls["n"] >= 2 else httpx.Response(500)

    cfg, store, dispatcher = build(tmp_path, handler, clock)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"retried": 1}
    assert store.due_deliveries(clock()) == []  # not due yet
    clock.advance(5.0)
    assert dispatcher.deliver_pending() == {"delivered": 1}
    assert calls["n"] == 2


def test_exhausted_retries_become_a_dead_letter(tmp_path: Path, clock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    config = make_config(
        tmp_path,
        routes=[
            Route(id="push-sink", event="push", destination="http://sink.test/hook", retries=1)
        ],
    )
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"retried": 1}
    clock.advance(5.0)
    assert dispatcher.deliver_pending() == {"dead": 1}
    dead = store.dead_letters()[0]
    assert dead["reason"] == "delivery"
    assert dead["report"] is None
    assert dead["payload"] == json.dumps(push_payload())


def test_assay_rejection_dead_letters_with_the_report(tmp_path: Path, clock) -> None:
    report = {
        "payloads_scanned": 1,
        "errors": 2,
        "warnings": 0,
        "groups": [{"fingerprint": "schema:type:members[*].zip", "path": "members[*].zip"}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "assay.test":
            return httpx.Response(200, json=report)
        raise AssertionError("the destination must not be called after a rejection")

    route = Route(
        id="validated",
        event="push",
        destination="http://sink.test/hook",
        assay={
            "url": "http://assay.test/assay",
            "schema": {"type": "object"},
        },
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"dead": 1}
    dead = store.dead_letters()[0]
    assert dead["reason"] == "validation"
    assert dead["report"] == report


def test_assay_outage_is_retried_then_dead_lettered(tmp_path: Path, clock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("assay down", request=request)

    route = Route(
        id="validated",
        event="push",
        destination="http://sink.test/hook",
        assay={"url": "http://assay.test/assay", "schema": {"type": "object"}},
        retries=1,
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"retried": 1}
    clock.advance(5.0)
    assert dispatcher.deliver_pending() == {"dead": 1}
    dead = store.dead_letters()[0]
    assert dead["reason"] == "assay-error"


def test_wrong_assay_response_fails_closed(tmp_path: Path, clock) -> None:
    calls = {"destinations": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "assay.test":
            return httpx.Response(200, json={"status": "ok", "version": "1.7.0"})
        calls["destinations"] += 1
        return sink_response()

    route = Route(
        id="validated",
        event="push",
        destination="http://sink.test/hook",
        assay={"url": "http://assay.test/assay", "schema": {"type": "object"}},
        retries=0,
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"dead": 1}
    assert calls["destinations"] == 0
    dead = store.dead_letters()[0]
    assert dead["reason"] == "assay-error"
    assert "not an Assay report" in dead["error"]


def test_assay_400_is_permanent_and_not_retried(tmp_path: Path, clock) -> None:
    calls = {"assay": 0, "destinations": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "assay.test":
            calls["assay"] += 1
            return httpx.Response(400, json={"detail": "unresolved schema reference"})
        calls["destinations"] += 1
        return sink_response()

    route = Route(
        id="validated",
        event="push",
        destination="http://sink.test/hook",
        assay={"url": "http://assay.test/assay", "schema": {"type": "object"}},
        retries=3,
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"dead": 1}
    assert calls["assay"] == 1
    assert calls["destinations"] == 0
    assert "HTTP 400" in store.dead_letters()[0]["error"]


def test_deliver_event_does_not_pull_forward_a_backoff_row(tmp_path: Path, clock) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return sink_response()

    cfg, store, dispatcher = build(tmp_path, handler, clock)
    event_id, _ = queue(store, cfg)
    route = cfg.routes[0]
    payload = push_payload()
    future = store.add_delivery(
        event_id,
        route.id,
        route.destination,
        build_body(route, "push", "d-1", payload),
        payload,
        now=clock() + 100,
    )
    store.reschedule(future, attempts=1, next_attempt_at=clock() + 100, error="later")
    assert dispatcher.deliver_event(event_id) == {"delivered": 1}
    assert calls["n"] == 1
    assert len(store.pending_for_event(event_id)) == 1


def test_route_headers_are_sent_to_the_destination(tmp_path: Path, clock) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return sink_response()

    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
        headers={"Authorization": "Bearer route-token"},
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"delivered": 1}
    assert seen[0].headers["authorization"] == "Bearer route-token"


def test_route_content_type_overrides_the_default(tmp_path: Path, clock) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return sink_response()

    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
        headers={"Content-Type": "application/vnd.switchyard+json"},
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    queue(store, cfg)
    assert dispatcher.deliver_pending() == {"delivered": 1}
    values = [value for key, value in seen[0].headers.items() if key.lower() == "content-type"]
    assert values == ["application/vnd.switchyard+json"]


def test_replay_uses_the_stored_destination(tmp_path: Path, clock) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return sink_response()

    old_route = Route(
        id="push-sink",
        event="push",
        destination="http://old.test/hook",
    )
    new_route = Route(
        id="push-sink",
        event="push",
        destination="http://new.test/hook",
    )
    store = Store(tmp_path / "switchyard.db")
    old_config = make_config(tmp_path, routes=[old_route])
    queue(store, old_config)
    dead_row = store.due_deliveries(clock())[0]
    store.mark_dead(dead_row, reason="delivery", error="exhausted", now=clock())
    dead = store.dead_letters()[0]
    replayed = store.replay(dead["id"], now=clock())
    assert replayed is not None
    new_config = make_config(tmp_path, routes=[new_route])
    dispatcher = Dispatcher(
        new_config,
        store,
        transport=transport(handler),
        clock=clock,
    )
    dispatcher.deliver_event(dead["event_id"])
    assert len(seen) == 1
    assert str(seen[0].url).startswith("http://old.test/")
    store.close()


def test_removed_route_dead_letters_and_replay_stays_dead(tmp_path: Path, clock) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return sink_response()

    old_route = Route(
        id="push-sink",
        event="push",
        destination="http://old.test/hook",
    )
    old_config = make_config(tmp_path, routes=[old_route])
    store = Store(old_config.database)
    event_id, _ = queue(store, old_config)
    dispatcher = Dispatcher(
        make_config(tmp_path, routes=[]),
        store,
        transport=transport(handler),
        clock=clock,
    )
    assert dispatcher.deliver_pending() == {"dead": 1}
    dead = store.dead_letters()[0]
    assert dead["reason"] == "route"
    assert dead["destination"] == "http://old.test/hook"
    assert seen == []

    replayed = store.replay(dead["id"], now=clock())
    assert replayed is not None
    dispatcher.deliver_event(event_id)
    assert seen == []
    assert len(store.dead_letters()) == 2
    store.close()


def test_unexpected_delivery_error_does_not_stop_the_worker(tmp_path: Path, clock) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("transport blew up")

    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
        retries=1,
    )
    config = make_config(tmp_path, routes=[route])
    cfg, store, dispatcher = build(tmp_path, handler, clock, config)
    event_id, _ = queue(store, cfg)
    assert dispatcher.deliver_pending() == {"retried": 1}
    assert store.pending_for_event(event_id)[0]["claimed_until"] is None


def test_dispatcher_reports_each_delivery_outcome(tmp_path: Path, clock) -> None:
    results: list[dict] = []
    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
    )
    config = make_config(tmp_path, routes=[route])
    store = Store(config.database)
    dispatcher = Dispatcher(
        config,
        store,
        transport=transport(lambda request: sink_response()),
        clock=clock,
        on_result=results.append,
    )
    queue(store, config)
    assert dispatcher.deliver_pending() == {"delivered": 1}
    assert results == [
        {
            "delivery_id": 1,
            "event_id": 1,
            "route_id": "push-sink",
            "result": "delivered",
        }
    ]
    store.close()
