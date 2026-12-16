"""Persistence: dedupe, queue queries and replay."""

from __future__ import annotations

import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from switchyard.store import Store


def test_delivery_ids_are_deduplicated(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        first, duplicate_first = store.add_event("d-1", "push", {"a": 1})
        second, duplicate_second = store.add_event("d-1", "push", {"a": 2})
        stored = store.event(first)
    assert first == second
    assert duplicate_first is False
    assert duplicate_second is True
    assert stored is not None
    assert json.loads(stored["payload"]) == {"a": 1}


def test_concurrent_writes_are_serialized(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(
                pool.map(
                    lambda index: store.add_event(f"d-{index}", "push", {"i": index}),
                    range(40),
                )
            )
        assert all(not duplicate for _, duplicate in results)
        assert len(store.recent_events(100)) == 40
        assert store.ping() is True


def test_due_deliveries_respect_the_clock(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {})
        store.add_delivery(event_id, "r", "http://a.test/", "{}", {}, now=100.0)
        assert store.due_deliveries(99.0) == []
        assert len(store.due_deliveries(100.0)) == 1


def test_a_dead_letter_keeps_the_report_and_replays(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"repository": {"full_name": "a/b"}})
        delivery_id = store.add_delivery(
            event_id, "r", "http://a.test/", '{"event": "push"}', {"a": 1}, now=100.0
        )
        delivery = store.due_deliveries(100.0)[0]
        report = {"errors": 1, "warnings": 0, "groups": [{"path": "members[*].zip"}]}
        dead_id = store.mark_dead(
            delivery, reason="validation", error="assay rejected", report=report, now=100.0
        )
        dead = store.dead_letter(dead_id)
        assert dead is not None
        assert dead["reason"] == "validation"
        assert dead["report"] == report
        assert dead["payload"] == json.dumps({"a": 1})

        replayed = store.replay(dead_id, now=200.0)
        assert replayed is not None
        pending = store.due_deliveries(200.0)
        assert len(pending) == 1
        assert pending[0]["id"] == replayed
        assert pending[0]["payload"] == json.dumps({"a": 1})

        assert store.delivery(delivery_id) is not None
        assert store.delivery(delivery_id)["status"] == "dead"


def test_replay_of_a_missing_dead_letter_is_none(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        assert store.replay(999, now=1.0) is None


def test_event_and_deliveries_are_inserted_atomically(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, duplicate = store.add_event_with_deliveries(
            "d-1",
            "push",
            {"a": 1},
            [
                ("route-a", "http://a.test/", '{"a": 1}'),
                ("route-b", "http://b.test/", '{"a": 1}'),
            ],
            now=10.0,
        )
        assert duplicate is False
        assert store.event(event_id) is not None
        assert len(store.due_deliveries(10.0)) == 2

        again, duplicate_again = store.add_event_with_deliveries(
            "d-1",
            "push",
            {"a": 1},
            [("route-c", "http://c.test/", '{"a": 1}')],
            now=20.0,
        )
        assert again == event_id
        assert duplicate_again is True
        assert len(store.due_deliveries(20.0)) == 2


def test_missing_deliveries_are_repaired_without_duplicating_existing_routes(
    tmp_path: Path,
) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"a": 1})
        store.add_delivery(event_id, "route-a", "http://a.test/", "{}", {"a": 1}, now=10.0)
        added = store.add_missing_deliveries(
            event_id,
            [
                ("route-a", "http://a.test/", "{}"),
                ("route-b", "http://b.test/", "{}"),
            ],
            payload={"a": 1},
            now=11.0,
        )
        assert added == 1
        assert len(store.pending_for_event(event_id)) == 2


def test_claim_due_is_exclusive_until_the_lease_expires(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"a": 1})
        store.add_delivery(event_id, "route", "http://a.test/", "{}", {"a": 1}, now=100.0)
        first = store.claim_due(100.0, lease_seconds=30.0)
        assert len(first) == 1
        assert store.claim_due(100.0, lease_seconds=30.0) == []
        assert len(store.claim_due(131.0, lease_seconds=30.0)) == 1
        store.reschedule(first[0]["id"], attempts=1, next_attempt_at=200.0, error="retry")
        assert len(store.claim_due(200.0, lease_seconds=30.0)) == 1


def test_dead_letter_summary_counts_can_be_backfilled(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"a": 1})
        delivery_id = store.add_delivery(
            event_id, "route", "http://a.test/", "{}", {"a": 1}, now=100.0
        )
        row = store.delivery(delivery_id)
        assert row is not None
        store.mark_dead(
            row,
            reason="validation",
            error="bad",
            report={"groups": [{"path": "a"}], "errors": 2},
            now=101.0,
        )
        store._connection.execute("UPDATE dead_letters SET group_count = 0, error_count = 0")
        store._connection.commit()
        store._backfill_dead_letter_counts()
        summary = store.dead_letter_summaries()[0]
        assert summary["group_count"] == 1
        assert summary["error_count"] == 2


def test_stale_claim_token_cannot_overwrite_a_newer_attempt(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"a": 1})
        store.add_delivery(event_id, "route", "http://a.test/", "{}", {"a": 1}, now=100.0)
        first = store.claim_due(100.0, lease_seconds=30.0)
        second = store.claim_due(131.0, lease_seconds=30.0)
        assert len(first) == 1
        assert len(second) == 1
        assert store.mark_delivered(first[0]["id"], claim_token=first[0]["claim_token"]) is False
        assert store.mark_delivered(second[0]["id"], claim_token=second[0]["claim_token"]) is True
        assert store.delivery(first[0]["id"])["status"] == "delivered"


def test_reopening_a_v060_database_backfills_summary_counts(tmp_path: Path) -> None:
    path = tmp_path / "db.sqlite"
    with Store(path) as store:
        _event_id, _ = store.add_event_with_deliveries(
            "d-1",
            "push",
            {"a": 1},
            [("route", "http://a.test/", "{}")],
            now=100.0,
        )
        row = store.due_deliveries(100.0)[0]
        store.mark_dead(
            row,
            reason="validation",
            error="bad",
            report={"groups": [{"path": "a"}], "errors": 2},
            now=101.0,
        )
        store._connection.execute("UPDATE dead_letters SET group_count = 0, error_count = 0")
        store._connection.execute("PRAGMA user_version = 0")
        store._connection.commit()
    with Store(path) as reopened:
        summary = reopened.dead_letter_summaries()[0]
        assert summary["group_count"] == 1
        assert summary["error_count"] == 2


def test_concurrent_startup_on_an_old_schema_is_serialized(tmp_path: Path) -> None:
    old_schema = """
    CREATE TABLE events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        delivery TEXT NOT NULL UNIQUE,
        event TEXT NOT NULL,
        payload TEXT NOT NULL,
        received_at REAL NOT NULL
    );
    CREATE TABLE deliveries (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        event_id INTEGER NOT NULL,
        route_id TEXT NOT NULL,
        destination TEXT NOT NULL,
        body TEXT NOT NULL,
        payload TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        attempts INTEGER NOT NULL DEFAULT 0,
        next_attempt_at REAL NOT NULL,
        last_error TEXT
    );
    CREATE TABLE dead_letters (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        delivery_id INTEGER NOT NULL,
        event_id INTEGER NOT NULL,
        route_id TEXT NOT NULL,
        destination TEXT NOT NULL,
        reason TEXT NOT NULL,
        body TEXT NOT NULL,
        payload TEXT NOT NULL,
        report TEXT,
        created_at REAL NOT NULL
    );
    """
    path = tmp_path / "old.sqlite"
    connection = sqlite3.connect(path)
    connection.executescript(old_schema)
    connection.commit()
    connection.close()

    with ThreadPoolExecutor(max_workers=8) as pool:
        stores = list(pool.map(lambda _: Store(path), range(8)))
    for store in stores:
        store.close()
    with Store(path) as reopened:
        columns = {
            str(row["name"])
            for row in reopened._connection.execute("PRAGMA table_info(deliveries)")
        }
        assert {"claimed_until", "claim_token"} <= columns
        version = reopened._connection.execute("PRAGMA user_version").fetchone()[0]
        assert version == 8


def test_recent_events_count_distinct_routes_not_replay_rows(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"a": 1})
        delivery = store.add_delivery(event_id, "r", "http://a.test/", "{}", {"a": 1}, now=10.0)
        store.mark_delivered(delivery)
        store.add_delivery(event_id, "r", "http://a.test/", "{}", {"a": 1}, now=20.0)
        event = store.recent_events(10)[0]
        assert event["routes"] == 1


def test_lookup_resend_and_rejection_counts(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        event_id, _ = store.add_event("d-1", "push", {"a": 1}, raw_body='{"a": 1}')
        delivery_id = store.add_delivery(event_id, "r", "http://a.test/", "{}", {"a": 1}, now=10.0)
        found = store.lookup("d-1")
        assert [row["id"] for row in found["events"]] == [event_id]
        assert [row["id"] for row in found["deliveries"]] == [delivery_id]
        assert found["has_more"] == {"events": False, "deliveries": False, "dead_letters": False}
        resent = store.resend(delivery_id, now=20.0)
        assert resent is not None
        assert len(store.lookup("d-1")["deliveries"]) == 2
        store.reject("signature", now=1.0)
        store.reject("signature", now=2.0)
        store.reject("invalid-json", now=3.0)
        counts = store.rejection_counts()
        assert counts["total"] == 3
        assert counts["reasons"] == {"invalid-json": 1, "signature": 2}
        dead_event, _ = store.add_event("d-dead", "push", {"a": 2})
        dead_delivery = store.add_delivery(
            dead_event, "r", "http://a.test/", "{}", {"a": 2}, now=10.0
        )
        dead_row = store.delivery(dead_delivery)
        assert dead_row is not None
        store.mark_dead(dead_row, reason="delivery", error="down", now=11.0)
        found_dead = store.lookup("d-dead")
        assert len(found_dead["dead_letters"]) == 1
        assert found_dead["dead_letters"][0]["reason"] == "delivery"


def test_prune_keeps_pending_and_dead_history_by_default(tmp_path: Path) -> None:
    with Store(tmp_path / "db.sqlite") as store:
        old_delivered, _ = store.add_event("d-old-delivered", "push", {"a": 1})
        delivery = store.add_delivery(
            old_delivered, "r", "http://a.test/", "{}", {"a": 1}, now=10.0
        )
        store.mark_delivered(delivery)

        old_dead, _ = store.add_event("d-old-dead", "push", {"a": 2})
        dead_delivery = store.add_delivery(
            old_dead, "r", "http://a.test/", "{}", {"a": 2}, now=10.0
        )
        row = store.delivery(dead_delivery)
        assert row is not None
        store.mark_dead(row, reason="delivery", error="down", now=10.0)

        old_pending, _ = store.add_event("d-old-pending", "push", {"a": 3})
        store.add_delivery(old_pending, "r", "http://a.test/", "{}", {"a": 3}, now=10.0)

        recent, _ = store.add_event("d-recent", "push", {"a": 4})
        recent_delivery = store.add_delivery(
            recent, "r", "http://a.test/", "{}", {"a": 4}, now=200.0
        )
        store.mark_delivered(recent_delivery)
        store._connection.execute(
            "UPDATE events SET received_at = CASE WHEN delivery = 'd-recent' THEN 200 ELSE 10 END"
        )
        store._connection.commit()

        preview = store.prune(older_than=100.0, dry_run=True)
        assert preview == {"events": 1, "deliveries": 1, "dead_letters": 0}
        assert store.event(old_delivered) is not None

        removed = store.prune(older_than=100.0)
        assert removed == {"events": 1, "deliveries": 1, "dead_letters": 0}
        assert store.event(old_delivered) is None
        assert store.event(old_dead) is not None
        assert store.event(old_pending) is not None
        assert store.event(recent) is not None

        removed_with_dead = store.prune(older_than=100.0, include_dead_letters=True)
        assert removed_with_dead == {"events": 1, "deliveries": 1, "dead_letters": 1}
        assert store.event(old_dead) is None
        assert store.event(old_pending) is not None
        assert store.event(recent) is not None
