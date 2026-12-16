"""HTTP surface: ingest, dedupe, DLQ inspection and replay."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from conftest import make_config, push_payload, sink_response, transport
from switchyard.api import create_app
from switchyard.config import Route
from switchyard.delivery import Dispatcher
from switchyard.security import sign
from switchyard.store import Store

SECRET = "s3cret"


def make_client(
    tmp_path: Path,
    handler,
    *,
    secret: str = SECRET,
    routes=None,
    max_body_bytes: int = 10 * 1024 * 1024,
    **config_kwargs,
):
    config = make_config(
        tmp_path,
        routes=routes,
        max_body_bytes=max_body_bytes,
        **config_kwargs,
    )
    store = Store(config.database)
    dispatcher = Dispatcher(config, store, transport=transport(handler), clock=lambda: 1000.0)
    return TestClient(create_app(config, store=store, dispatcher=dispatcher, secret=secret)), store


def post(
    client: TestClient,
    payload: dict,
    *,
    delivery: str = "d-1",
    event: str = "push",
    secret: str = SECRET,
):
    body = json.dumps(payload).encode()
    headers = {
        "X-Hub-Signature-256": sign(secret, body),
        "X-GitHub-Delivery": delivery,
        "X-GitHub-Event": event,
        "content-type": "application/json",
    }
    return client.post("/webhooks/github", content=body, headers=headers)


def test_health(tmp_path: Path) -> None:
    client, store = make_client(tmp_path, lambda request: sink_response())
    store.heartbeat(1000.0)
    payload = client.get("/health").json()
    assert payload["status"] == "ok"
    assert payload["worker"]["stale"] is False


def test_health_reports_a_stale_worker(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    response = client.get("/health")
    assert response.status_code == 503
    assert response.json()["worker"]["stale"] is True


def test_unknown_host_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    assert client.get("/ui/stats", headers={"host": "evil.example"}).status_code == 400


def test_configured_host_is_allowed(tmp_path: Path) -> None:
    client, _ = make_client(
        tmp_path,
        lambda request: sink_response(),
        allowed_hosts=("switchyard.test",),
    )
    assert client.get("/ui/stats", headers={"host": "switchyard.test"}).status_code == 200


def test_admin_auth_protects_the_dashboard_and_operator_api(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("SWITCHYARD_DEMO_ADMIN", "correct horse")
    client, store = make_client(
        tmp_path,
        lambda request: sink_response(),
        admin_password_env="SWITCHYARD_DEMO_ADMIN",
    )
    store.heartbeat(1000.0)
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 401
    assert client.get("/ui/stats").status_code == 401
    credentials = base64.b64encode(b"admin:correct horse").decode()
    assert client.get("/", headers={"Authorization": f"Basic {credentials}"}).status_code == 200


def test_missing_admin_password_fails_closed(tmp_path: Path) -> None:
    config = make_config(tmp_path, admin_password_env="SWITCHYARD_MISSING_ADMIN")
    with pytest.raises(RuntimeError, match="SWITCHYARD_MISSING_ADMIN"):
        create_app(config, secret=SECRET)


def test_health_reports_a_closed_database(tmp_path: Path) -> None:
    client, store = make_client(tmp_path, lambda request: sink_response())
    store.close()
    assert client.get("/health").status_code == 503


def test_health_reports_a_read_only_database(tmp_path: Path) -> None:
    client, store = make_client(tmp_path, lambda request: sink_response())
    store._connection.execute("PRAGMA query_only = ON")
    store._connection.commit()
    assert client.get("/health").status_code == 503


def test_routing_failure_does_not_store_the_event(tmp_path: Path) -> None:
    route = Route(
        id="broken",
        event="push",
        destination="http://sink.test/hook",
        transform={"repo": "payload.repository.missing"},
    )
    client, store = make_client(tmp_path, lambda request: sink_response(), routes=[route])
    response = post(client, push_payload(), delivery="route-fail")
    assert response.status_code == 500
    assert store.find_event("route-fail") is None


def test_webhook_body_limit_is_a_413(tmp_path: Path) -> None:
    client, store = make_client(tmp_path, lambda request: sink_response(), max_body_bytes=10)
    response = post(client, push_payload(), delivery="too-big")
    assert response.status_code == 413
    assert store.find_event("too-big") is None


def test_valid_delivery_is_accepted_and_sent(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return sink_response()

    client, store = make_client(tmp_path, handler)
    response = post(client, push_payload())
    assert response.status_code == 202
    assert response.json()["deliveries"] == 1
    assert len(seen) == 1
    assert json.loads(seen[0].content)["payload"]["repository"]["full_name"] == "sanseryf/assay"
    assert store.due_deliveries(2000.0) == []  # delivered, not pending


def test_duplicate_delivery_id_is_not_processed_twice(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return sink_response()

    client, _ = make_client(tmp_path, handler)
    assert post(client, push_payload()).status_code == 202
    second = post(client, push_payload(), delivery="d-1")
    assert second.status_code == 200
    assert second.json()["duplicate"] is True
    assert calls["n"] == 1


def test_bad_signature_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    body = json.dumps(push_payload()).encode()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": "sha256=" + "0" * 64,
            "X-GitHub-Delivery": "d-1",
            "X-GitHub-Event": "push",
        },
    )
    assert response.status_code == 401


def test_missing_delivery_header_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    body = json.dumps(push_payload()).encode()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(SECRET, body),
            "X-GitHub-Event": "push",
        },
    )
    assert response.status_code == 400


def test_missing_secret_is_a_503(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response(), secret="")
    body = json.dumps(push_payload()).encode()
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(SECRET, body),
            "X-GitHub-Delivery": "d-1",
            "X-GitHub-Event": "push",
        },
    )
    assert response.status_code == 503


def test_action_routing_sends_nothing_when_it_does_not_match(tmp_path: Path) -> None:
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return sink_response()

    route = Route(
        id="opened-only",
        event="pull_request",
        action="opened",
        destination="http://sink.test/hook",
    )
    client, _ = make_client(tmp_path, handler, routes=[route])
    response = post(client, {"action": "closed"}, event="pull_request")
    assert response.status_code == 202
    assert response.json()["deliveries"] == 0
    assert calls["n"] == 0


def test_event_is_readable_after_ingest(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    event_id = post(client, push_payload()).json()["event_id"]
    event = client.get(f"/events/{event_id}").json()
    assert event["event"] == "push"
    assert event["payload"]["repository"]["full_name"] == "sanseryf/assay"


def test_dead_letters_can_be_filtered_by_reason(tmp_path: Path) -> None:
    client, store = make_client(tmp_path, lambda request: sink_response())
    event_id, _ = store.add_event("d-1", "push", {"a": 1})
    delivery_id = store.add_delivery(
        event_id, "push-sink", "http://sink.test/hook", "{}", {"a": 1}, now=1.0
    )
    delivery = store.delivery(delivery_id)
    assert delivery is not None
    store.mark_dead(delivery, reason="validation", error="bad", now=1.0)

    validation = client.get("/dlq?reason=validation").json()["dead_letters"]
    delivery_rows = client.get("/dlq?reason=delivery").json()["dead_letters"]
    assert len(validation) == 1
    assert delivery_rows == []
    assert len(client.get("/dlq?limit=0").json()["dead_letters"]) == 1


def test_validation_failure_lands_in_the_dlq_with_the_report(tmp_path: Path) -> None:
    report = {
        "payloads_scanned": 1,
        "errors": 2,
        "warnings": 0,
        "groups": [{"fingerprint": "schema:type", "path": "members[*].zip"}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "assay.test":
            return httpx.Response(200, json=report)
        return sink_response()

    route = Route(
        id="validated",
        event="push",
        destination="http://sink.test/hook",
        assay={"url": "http://assay.test/assay", "schema": {"type": "object"}},
    )
    client, _ = make_client(tmp_path, handler, routes=[route])
    assert post(client, push_payload()).status_code == 202

    letters = client.get("/dlq").json()["dead_letters"]
    assert len(letters) == 1
    assert letters[0]["reason"] == "validation"
    assert letters[0]["group_count"] == len(report["groups"])
    assert letters[0]["error_count"] == report["errors"]
    assert "report" not in letters[0]

    replay = client.post(
        f"/dlq/{letters[0]['id']}/replay",
        headers={"X-Requested-With": "switchyard"},
    )
    assert replay.status_code == 202
    assert replay.json()["replayed"] is True


def test_dlq_404s(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    assert client.get("/dlq/999").status_code == 404
    assert (
        client.post(
            "/dlq/999/replay",
            headers={"X-Requested-With": "switchyard"},
        ).status_code
        == 404
    )


def test_lookup_resend_and_rejected_webhook_counts(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    bad = client.post(
        "/webhooks/github",
        content=b'{"a": 1}',
        headers={
            "X-GitHub-Delivery": "d-1",
            "X-GitHub-Event": "push",
            "X-Hub-Signature-256": "sha256=bad",
        },
    )
    assert bad.status_code == 401
    stats = client.get("/ui/stats").json()
    assert stats["rejections"]["total"] == 1
    assert stats["rejections"]["reasons"] == {"signature": 1}

    assert post(client, push_payload(), delivery="lookup-1").status_code == 202
    found = client.get("/ui/lookup?q=lookup-1").json()
    assert len(found["events"]) == 1
    assert found["events"][0]["delivery"] == "lookup-1"
    assert found["deliveries"]
    delivery_id = found["deliveries"][0]["id"]
    assert client.post(f"/deliveries/{delivery_id}/resend").status_code == 403
    resent = client.post(
        f"/deliveries/{delivery_id}/resend",
        headers={"X-Requested-With": "switchyard"},
    )
    assert resent.status_code == 202
    assert resent.json()["event_id"] == found["events"][0]["id"]
    assert len(client.get("/ui/lookup?q=lookup-1").json()["deliveries"]) >= 2


def test_replay_idempotency_key_reuses_the_delivery_and_records_history(tmp_path: Path) -> None:
    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
        retries=0,
    )
    client, _ = make_client(
        tmp_path,
        lambda request: httpx.Response(500),
        routes=[route],
    )
    assert post(client, push_payload()).status_code == 202
    letter = client.get("/dlq").json()["dead_letters"][0]
    headers = {"X-Requested-With": "switchyard", "Idempotency-Key": "replay-1"}
    first = client.post(f"/dlq/{letter['id']}/replay", headers=headers)
    second = client.post(f"/dlq/{letter['id']}/replay", headers=headers)
    assert first.status_code == 202
    assert second.status_code == 202
    assert first.json()["duplicate"] is False
    assert second.json()["duplicate"] is True
    assert first.json()["delivery_id"] == second.json()["delivery_id"]

    detail = client.get(f"/dlq/{letter['id']}").json()
    assert len(detail["replays"]) == 1
    assert detail["replays"][0]["delivery_id"] == first.json()["delivery_id"]

    other = next(
        item for item in client.get("/dlq").json()["dead_letters"] if item["id"] != letter["id"]
    )
    conflict = client.post(
        f"/dlq/{other['id']}/replay",
        headers={"X-Requested-With": "switchyard", "Idempotency-Key": "replay-1"},
    )
    assert conflict.status_code == 409


def test_replay_requires_the_requested_with_header(tmp_path: Path) -> None:
    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
        retries=0,
    )
    client, _ = make_client(
        tmp_path,
        lambda request: httpx.Response(500),
        routes=[route],
    )
    assert post(client, push_payload()).status_code == 202
    letters = client.get("/dlq").json()["dead_letters"]
    assert letters
    response = client.post(f"/dlq/{letters[0]['id']}/replay")
    assert response.status_code == 403


def test_replay_rejects_a_cross_origin_request(tmp_path: Path) -> None:
    route = Route(
        id="push-sink",
        event="push",
        destination="http://sink.test/hook",
        retries=0,
    )
    client, _ = make_client(
        tmp_path,
        lambda request: httpx.Response(500),
        routes=[route],
    )
    assert post(client, push_payload()).status_code == 202
    letters = client.get("/dlq").json()["dead_letters"]
    assert letters
    response = client.post(
        f"/dlq/{letters[0]['id']}/replay",
        headers={"X-Requested-With": "switchyard", "Origin": "http://evil.test"},
    )
    assert response.status_code == 403


def test_duplicate_retry_repairs_missing_route_deliveries(tmp_path: Path) -> None:
    routes = [
        Route(
            id="route-a",
            event="push",
            destination="http://a.test/",
        ),
        Route(
            id="route-b",
            event="push",
            destination="http://b.test/",
        ),
    ]
    config = make_config(tmp_path, routes=routes)
    store = Store(config.database)
    payload = push_payload()
    event_id, _ = store.add_event("d-repair", "push", payload)
    store.add_delivery(
        event_id,
        "route-a",
        "http://a.test/",
        json.dumps(payload),
        payload,
        now=1000.0,
    )
    dispatcher = Dispatcher(
        config,
        store,
        transport=transport(lambda request: sink_response()),
        clock=lambda: 1000.0,
    )
    client = TestClient(create_app(config, store=store, dispatcher=dispatcher, secret=SECRET))
    response = post(client, payload, delivery="d-repair")
    assert response.status_code == 200
    assert response.json()["duplicate"] is True
    assert response.json()["deliveries"] == 1
    assert len(store.recent_deliveries()) == 2


def test_duplicate_with_different_event_header_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    assert post(client, push_payload(), delivery="d-1").status_code == 202
    response = post(client, push_payload(), delivery="d-1", event="issues")
    assert response.status_code == 409


def test_assay_validation_uses_the_raw_signed_body(tmp_path: Path) -> None:
    captured: dict = {}
    report = {
        "payloads_scanned": 1,
        "errors": 0,
        "warnings": 0,
        "groups": [],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "assay.test":
            captured["path"] = request.url.path
            captured["body"] = json.loads(request.content)
            return httpx.Response(200, json=report)
        return sink_response()

    route = Route(
        id="members",
        event="member",
        destination="http://sink.test/hook",
        assay={"url": "http://assay.test/assay", "schema": {"type": "object"}},
    )
    client, store = make_client(tmp_path, handler, routes=[route])
    body = b'{"members":[{"zip":"75071"}],"members":[{"zip":"07030"}]}'
    response = client.post(
        "/webhooks/github",
        content=body,
        headers={
            "X-Hub-Signature-256": sign(SECRET, body),
            "X-GitHub-Delivery": "raw-1",
            "X-GitHub-Event": "member",
            "content-type": "application/json",
        },
    )
    assert response.status_code == 202
    assert captured["path"] == "/assay/batch"
    assert captured["body"]["texts"] == [body.decode("utf-8")]
    event = store.find_event("raw-1")
    assert event is not None
    assert store.event(event)["raw"] == body.decode("utf-8")


def test_duplicate_with_different_payload_is_rejected(tmp_path: Path) -> None:
    client, _ = make_client(tmp_path, lambda request: sink_response())
    assert post(client, push_payload(), delivery="d-1").status_code == 202
    response = post(client, push_payload(ref="refs/heads/other"), delivery="d-1")
    assert response.status_code == 409
