"""SQLite persistence: events, deliveries and dead letters.

The delivery table is the queue. A row is due when ``next_attempt_at`` has passed and
its status is ``pending``; the dispatcher moves it to ``delivered`` or to
``dead_letters`` when attempts are exhausted. Nothing is deleted: replaying a dead
letter creates a new delivery for the same event.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable
from functools import wraps
from pathlib import Path
from typing import Any, TypeVar, cast
from uuid import uuid4

SCHEMA_VERSION = 8

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery TEXT NOT NULL UNIQUE,
    event TEXT NOT NULL,
    payload TEXT NOT NULL,
    raw TEXT,
    received_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id INTEGER NOT NULL,
    route_id TEXT NOT NULL,
    destination TEXT NOT NULL,
    body TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL NOT NULL,
    claimed_until REAL,
    claim_token TEXT,
    last_error TEXT
);
CREATE INDEX IF NOT EXISTS idx_deliveries_due ON deliveries(status, next_attempt_at);
CREATE INDEX IF NOT EXISTS idx_deliveries_event ON deliveries(event_id, status);
CREATE INDEX IF NOT EXISTS idx_deliveries_status_id ON deliveries(status, id);
CREATE TABLE IF NOT EXISTS dead_letters (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_id INTEGER NOT NULL,
    event_id INTEGER NOT NULL,
    route_id TEXT NOT NULL,
    destination TEXT NOT NULL,
    reason TEXT NOT NULL,
    body TEXT NOT NULL,
    payload TEXT NOT NULL,
    report TEXT,
    error TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    group_count INTEGER NOT NULL DEFAULT 0,
    error_count INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dead_letters_reason ON dead_letters(reason, id);
CREATE TABLE IF NOT EXISTS replays (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dead_letter_id INTEGER NOT NULL,
    delivery_id INTEGER NOT NULL,
    idempotency_key TEXT UNIQUE,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_replays_dead_letter ON replays(dead_letter_id, id);
CREATE TABLE IF NOT EXISTS worker_heartbeats (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS webhook_rejections (
    reason TEXT PRIMARY KEY,
    count INTEGER NOT NULL DEFAULT 0,
    last_at REAL
);
"""


class DuplicateEvent(Exception):
    """The delivery id has been seen before; the payload was not stored twice."""


class ReplayConflict(Exception):
    """An idempotency key was reused for a different dead letter."""


F = TypeVar("F", bound=Callable[..., Any])


def _locked(method: F) -> F:
    """Serialize access to the shared SQLite connection across request threads."""

    @wraps(method)
    def wrapper(self: Store, *args: Any, **kwargs: Any) -> Any:
        """Acquire the store lock, call the method, and release the lock."""
        with self._lock:
            return method(self, *args, **kwargs)

    return cast(F, wrapper)


class Store:
    """A thin, explicit data layer; no ORM, no hidden queries."""

    def __init__(self, path: Path | str) -> None:
        """Open the SQLite database and ensure the schema exists."""
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._connection = sqlite3.connect(
            self.path,
            check_same_thread=False,
            timeout=30.0,
        )
        self._connection.row_factory = sqlite3.Row
        self._enable_wal()
        self._initialize()

    def _enable_wal(self) -> None:
        """Switch to WAL, retrying while another process is opening the database."""
        for attempt in range(60):
            try:
                self._connection.execute("PRAGMA journal_mode = WAL")
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower() or attempt == 59:
                    raise
                time.sleep(0.1)

    def _initialize(self) -> None:
        """Create schema and run migrations under one write lock."""
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            for statement in SCHEMA.split(";"):
                if statement.strip():
                    self._connection.execute(statement)
            self._migrate()
            self._connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise

    def _migrate(self) -> None:
        """Apply additive migrations; the caller holds the write lock."""
        version = int(self._connection.execute("PRAGMA user_version").fetchone()[0])
        event_columns = {
            str(row["name"]) for row in self._connection.execute("PRAGMA table_info(events)")
        }
        if "raw" not in event_columns:
            self._connection.execute("ALTER TABLE events ADD COLUMN raw TEXT")
        delivery_columns = {
            str(row["name"]) for row in self._connection.execute("PRAGMA table_info(deliveries)")
        }
        if "claimed_until" not in delivery_columns:
            self._connection.execute("ALTER TABLE deliveries ADD COLUMN claimed_until REAL")
        if "claim_token" not in delivery_columns:
            self._connection.execute("ALTER TABLE deliveries ADD COLUMN claim_token TEXT")
        dead_columns = {
            str(row["name"]) for row in self._connection.execute("PRAGMA table_info(dead_letters)")
        }
        added_counts = False
        if "group_count" not in dead_columns:
            self._connection.execute(
                "ALTER TABLE dead_letters ADD COLUMN group_count INTEGER NOT NULL DEFAULT 0"
            )
            added_counts = True
        if "error_count" not in dead_columns:
            self._connection.execute(
                "ALTER TABLE dead_letters ADD COLUMN error_count INTEGER NOT NULL DEFAULT 0"
            )
            added_counts = True
        if "error" not in dead_columns:
            self._connection.execute("ALTER TABLE dead_letters ADD COLUMN error TEXT")
        if "attempts" not in dead_columns:
            self._connection.execute(
                "ALTER TABLE dead_letters ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0"
            )
        if added_counts or version < SCHEMA_VERSION:
            self._backfill_dead_letter_counts()
            self._backfill_dead_letter_errors()

    def _backfill_dead_letter_counts(self) -> None:
        """Populate summary counts for dead letters created before they were stored."""
        rows = self._connection.execute(
            "SELECT id, report FROM dead_letters WHERE report IS NOT NULL"
        ).fetchall()
        for row in rows:
            report = json.loads(row["report"])
            self._connection.execute(
                "UPDATE dead_letters SET group_count = ?, error_count = ? WHERE id = ?",
                (
                    len(report.get("groups", [])),
                    int(report.get("errors", 0)),
                    row["id"],
                ),
            )

    def _backfill_dead_letter_errors(self) -> None:
        """Recover the last error and attempt count for pre-migration dead letters."""
        self._connection.execute(
            "UPDATE dead_letters SET error = ("
            "SELECT last_error FROM deliveries WHERE deliveries.id = dead_letters.delivery_id"
            ") WHERE error IS NULL"
        )
        self._connection.execute(
            "UPDATE dead_letters SET attempts = ("
            "SELECT attempts FROM deliveries WHERE deliveries.id = dead_letters.delivery_id"
            ") WHERE attempts = 0"
        )

    @_locked
    def close(self) -> None:
        """Close the SQLite connection."""
        self._connection.close()

    @_locked
    def ping(self) -> bool:
        """Return True when the schema exists and SQLite can take a write lock."""
        table = self._connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'deliveries'"
        ).fetchone()
        if table is None:
            raise sqlite3.DatabaseError("deliveries table is missing")
        try:
            self._connection.execute("BEGIN IMMEDIATE")
        finally:
            if self._connection.in_transaction:
                self._connection.rollback()
        return True

    @_locked
    def heartbeat(self, now: float) -> None:
        """Record that a retry worker is alive."""
        with self._connection:
            self._connection.execute(
                "INSERT INTO worker_heartbeats (id, updated_at) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at",
                (now,),
            )

    @_locked
    def worker_heartbeat(self) -> float | None:
        """Return the last worker heartbeat, or ``None`` when none was recorded."""
        row = self._connection.execute(
            "SELECT updated_at FROM worker_heartbeats WHERE id = 1"
        ).fetchone()
        return float(row["updated_at"]) if row is not None else None

    @_locked
    def prune(
        self,
        *,
        older_than: float,
        include_dead_letters: bool = False,
        dry_run: bool = False,
    ) -> dict[str, int]:
        """Delete settled events older than a cutoff, optionally including dead letters.

        Pending deliveries and events with dead letters are retained unless
        ``include_dead_letters`` is true. All deletes for a selected event happen in
        one transaction, so a replayable event cannot be partially removed.
        """
        with self._connection:
            rows = self._connection.execute(
                "SELECT e.id FROM events e "
                "WHERE e.received_at < ? "
                "AND NOT EXISTS ("
                "SELECT 1 FROM deliveries d WHERE d.event_id = e.id AND d.status = 'pending'"
                ") "
                "AND (? OR NOT EXISTS ("
                "SELECT 1 FROM dead_letters dl WHERE dl.event_id = e.id"
                "))",
                (older_than, include_dead_letters),
            ).fetchall()
            event_ids = [int(row["id"]) for row in rows]
            if not event_ids:
                return {"events": 0, "deliveries": 0, "dead_letters": 0}
            placeholders = ",".join("?" for _ in event_ids)
            delivery_count = int(
                self._connection.execute(
                    f"SELECT COUNT(*) AS n FROM deliveries WHERE event_id IN ({placeholders})",
                    event_ids,
                ).fetchone()["n"]
            )
            dead_count = int(
                self._connection.execute(
                    f"SELECT COUNT(*) AS n FROM dead_letters WHERE event_id IN ({placeholders})",
                    event_ids,
                ).fetchone()["n"]
            )
            if not dry_run:
                if include_dead_letters:
                    self._connection.execute(
                        f"DELETE FROM dead_letters WHERE event_id IN ({placeholders})",
                        event_ids,
                    )
                self._connection.execute(
                    f"DELETE FROM deliveries WHERE event_id IN ({placeholders})",
                    event_ids,
                )
                self._connection.execute(
                    f"DELETE FROM events WHERE id IN ({placeholders})",
                    event_ids,
                )
        return {
            "events": len(event_ids),
            "deliveries": delivery_count,
            "dead_letters": dead_count if include_dead_letters else 0,
        }

    def __enter__(self) -> Store:
        """Return this store for use in a with statement."""
        return self

    def __exit__(self, *_: object) -> None:
        """Close the store when leaving a with statement."""
        self.close()

    # ------------------------------------------------------------------ events

    @_locked
    def add_event(
        self,
        delivery: str,
        event: str,
        payload: dict[str, Any],
        *,
        raw_body: str | None = None,
    ) -> tuple[int, bool]:
        """Insert once; ``(event_id, duplicate)`` on repeat delivery ids."""
        try:
            cursor = self._connection.execute(
                "INSERT INTO events (delivery, event, payload, raw, received_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    delivery,
                    event,
                    json.dumps(payload, ensure_ascii=False),
                    raw_body,
                    time.time(),
                ),
            )
            self._connection.commit()
            return int(cursor.lastrowid or 0), False
        except sqlite3.IntegrityError:
            row = self._connection.execute(
                "SELECT id FROM events WHERE delivery = ?", (delivery,)
            ).fetchone()
            if row is None:  # pragma: no cover - the unique index guarantees one
                raise
            return int(row["id"]), True

    @_locked
    def event(self, event_id: int) -> dict[str, Any] | None:
        """Return one event, or ``None`` when the id is unknown."""
        row = self._connection.execute("SELECT * FROM events WHERE id = ?", (event_id,)).fetchone()
        return dict(row) if row else None

    @_locked
    def add_missing_deliveries(
        self,
        event_id: int,
        deliveries: list[tuple[str, str, str]],
        *,
        payload: dict[str, Any],
        now: float,
    ) -> int:
        """Repair a deduplicated event by adding routes it has no delivery for."""
        payload_text = json.dumps(payload, ensure_ascii=False)
        self._connection.execute("BEGIN IMMEDIATE")
        try:
            existing = {
                str(row["route_id"])
                for row in self._connection.execute(
                    "SELECT DISTINCT route_id FROM deliveries WHERE event_id = ?", (event_id,)
                )
            }
            added = 0
            for route_id, destination, body in deliveries:
                if route_id in existing:
                    continue
                self._connection.execute(
                    "INSERT INTO deliveries "
                    "(event_id, route_id, destination, body, payload, status, attempts, next_attempt_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
                    (event_id, route_id, destination, body, payload_text, now),
                )
                existing.add(route_id)
                added += 1
            self._connection.commit()
        except Exception:
            self._connection.rollback()
            raise
        return added

    @_locked
    def find_event(self, delivery: str) -> int | None:
        """Return the event id for a delivery header, or ``None`` if it is new."""
        row = self._connection.execute(
            "SELECT id FROM events WHERE delivery = ?", (delivery,)
        ).fetchone()
        return int(row["id"]) if row else None

    @_locked
    def add_event_with_deliveries(
        self,
        delivery: str,
        event: str,
        payload: dict[str, Any],
        deliveries: list[tuple[str, str, str]],
        *,
        now: float,
        raw_body: str | None = None,
    ) -> tuple[int, bool]:
        """Insert an event and all its deliveries in one transaction.

        A crash cannot leave a deduplicated event with missing route rows. If another
        process wins the unique delivery id, return that event and ``duplicate=True``.
        """
        payload_text = json.dumps(payload, ensure_ascii=False)
        try:
            with self._connection:
                cursor = self._connection.execute(
                    "INSERT INTO events (delivery, event, payload, raw, received_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (delivery, event, payload_text, raw_body, now),
                )
                event_id = int(cursor.lastrowid or 0)
                for route_id, destination, body in deliveries:
                    self._connection.execute(
                        "INSERT INTO deliveries "
                        "(event_id, route_id, destination, body, payload, status, attempts, next_attempt_at) "
                        "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
                        (event_id, route_id, destination, body, payload_text, now),
                    )
        except sqlite3.IntegrityError:
            row = self._connection.execute(
                "SELECT id FROM events WHERE delivery = ?", (delivery,)
            ).fetchone()
            if row is None:  # pragma: no cover - the unique index guarantees one
                raise
            return int(row["id"]), True
        return event_id, False

    # ------------------------------------------------------------------ deliveries

    @_locked
    def add_delivery(
        self,
        event_id: int,
        route_id: str,
        destination: str,
        body: str,
        payload: dict[str, Any],
        *,
        now: float,
    ) -> int:
        """Insert a pending delivery for an event's route."""
        cursor = self._connection.execute(
            "INSERT INTO deliveries "
            "(event_id, route_id, destination, body, payload, status, attempts, next_attempt_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
            (event_id, route_id, destination, body, json.dumps(payload), now),
        )
        self._connection.commit()
        return int(cursor.lastrowid or 0)

    @_locked
    def due_deliveries(self, now: float, limit: int = 50) -> list[dict[str, Any]]:
        """Pending deliveries whose next attempt time has arrived."""
        rows = self._connection.execute(
            "SELECT * FROM deliveries WHERE status = 'pending' AND next_attempt_at <= ? "
            "ORDER BY next_attempt_at LIMIT ?",
            (now, limit),
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def claim_due(
        self, now: float, limit: int = 50, *, lease_seconds: float = 300.0
    ) -> list[dict[str, Any]]:
        """Atomically lease due rows so only one process delivers each attempt."""
        token = uuid4().hex
        with self._connection:
            rows = self._connection.execute(
                "UPDATE deliveries SET claimed_until = ?, claim_token = ? "
                "WHERE id IN ("
                "SELECT id FROM deliveries WHERE status = 'pending' AND next_attempt_at <= ? "
                "AND (claimed_until IS NULL OR claimed_until <= ?) "
                "ORDER BY next_attempt_at LIMIT ?"
                ") RETURNING *",
                (now + lease_seconds, token, now, now, limit),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                raw_row = self._connection.execute(
                    "SELECT raw FROM events WHERE id = ?", (item["event_id"],)
                ).fetchone()
                item["event_raw"] = raw_row["raw"] if raw_row else None
                result.append(item)
        return result

    @_locked
    def claim_event(
        self,
        event_id: int,
        now: float,
        *,
        lease_seconds: float = 300.0,
        limit: int = 1,
    ) -> list[dict[str, Any]]:
        """Lease due rows for one event; a claimed row is invisible to other workers."""
        token = uuid4().hex
        with self._connection:
            rows = self._connection.execute(
                "UPDATE deliveries SET claimed_until = ?, claim_token = ? "
                "WHERE id IN ("
                "SELECT id FROM deliveries WHERE event_id = ? AND status = 'pending' "
                "AND next_attempt_at <= ? AND (claimed_until IS NULL OR claimed_until <= ?) "
                "ORDER BY next_attempt_at LIMIT ?"
                ") RETURNING *",
                (now + lease_seconds, token, event_id, now, now, limit),
            ).fetchall()
            result = []
            for row in rows:
                item = dict(row)
                raw_row = self._connection.execute(
                    "SELECT raw FROM events WHERE id = ?", (item["event_id"],)
                ).fetchone()
                item["event_raw"] = raw_row["raw"] if raw_row else None
                result.append(item)
        return result

    @_locked
    def pending_for_event(self, event_id: int) -> list[dict[str, Any]]:
        """All pending deliveries for one event."""
        rows = self._connection.execute(
            "SELECT * FROM deliveries WHERE event_id = ? AND status = 'pending'", (event_id,)
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def delivery(self, delivery_id: int) -> dict[str, Any] | None:
        """Return one delivery row, or None."""
        row = self._connection.execute(
            "SELECT * FROM deliveries WHERE id = ?", (delivery_id,)
        ).fetchone()
        return dict(row) if row else None

    @_locked
    def mark_delivered(self, delivery_id: int, *, claim_token: str | None = None) -> bool:
        """Mark a delivery delivered, only if the claimant still owns it."""
        if claim_token is None:
            cursor = self._connection.execute(
                "UPDATE deliveries SET status = 'delivered', claimed_until = NULL, "
                "claim_token = NULL, last_error = NULL WHERE id = ?",
                (delivery_id,),
            )
        else:
            cursor = self._connection.execute(
                "UPDATE deliveries SET status = 'delivered', claimed_until = NULL, "
                "claim_token = NULL, last_error = NULL "
                "WHERE id = ? AND status = 'pending' AND claim_token = ?",
                (delivery_id, claim_token),
            )
        self._connection.commit()
        return cursor.rowcount > 0

    @_locked
    def reschedule(
        self,
        delivery_id: int,
        *,
        attempts: int,
        next_attempt_at: float,
        error: str,
        claim_token: str | None = None,
    ) -> bool:
        """Record a failed attempt and schedule the next one if still owned."""
        if claim_token is None:
            cursor = self._connection.execute(
                "UPDATE deliveries SET attempts = ?, next_attempt_at = ?, claimed_until = NULL, "
                "claim_token = NULL, last_error = ? WHERE id = ?",
                (attempts, next_attempt_at, error, delivery_id),
            )
        else:
            cursor = self._connection.execute(
                "UPDATE deliveries SET attempts = ?, next_attempt_at = ?, claimed_until = NULL, "
                "claim_token = NULL, last_error = ? "
                "WHERE id = ? AND status = 'pending' AND claim_token = ?",
                (attempts, next_attempt_at, error, delivery_id, claim_token),
            )
        self._connection.commit()
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ dead letters

    @_locked
    def mark_dead(
        self,
        delivery: dict[str, Any],
        *,
        reason: str,
        error: str,
        report: dict[str, Any] | None = None,
        attempts: int | None = None,
        claim_token: str | None = None,
        now: float,
    ) -> int | None:
        """Move a delivery to the DLQ in one transaction if the claimant still owns it.

        The delivery update and the dead-letter insert must not diverge: a delivery
        marked dead without its row would be invisible to replay, and a dead letter
        without the status update would be retried forever.
        """
        final_attempts = attempts if attempts is not None else int(delivery["attempts"])
        with self._connection:
            if claim_token is None:
                cursor = self._connection.execute(
                    "UPDATE deliveries SET status = 'dead', claimed_until = NULL, claim_token = NULL, "
                    "attempts = ?, last_error = ? WHERE id = ?",
                    (final_attempts, error, delivery["id"]),
                )
            else:
                cursor = self._connection.execute(
                    "UPDATE deliveries SET status = 'dead', claimed_until = NULL, claim_token = NULL, "
                    "attempts = ?, last_error = ? "
                    "WHERE id = ? AND status = 'pending' AND claim_token = ?",
                    (final_attempts, error, delivery["id"], claim_token),
                )
            if cursor.rowcount == 0:
                return None
            cursor = self._connection.execute(
                "INSERT INTO dead_letters "
                "(delivery_id, event_id, route_id, destination, reason, body, payload, report, "
                "error, attempts, group_count, error_count, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    delivery["id"],
                    delivery["event_id"],
                    delivery["route_id"],
                    delivery["destination"],
                    reason,
                    delivery["body"],
                    delivery["payload"],
                    json.dumps(report, ensure_ascii=False) if report is not None else None,
                    error,
                    final_attempts,
                    len(report.get("groups", [])) if report else 0,
                    int(report.get("errors", 0)) if report else 0,
                    now,
                ),
            )
        return int(cursor.lastrowid or 0)

    @_locked
    def dead_letters(self, limit: int = 100, reason: str | None = None) -> list[dict[str, Any]]:
        """Recent dead letters, newest first, optionally narrowed to one reason."""
        query = "SELECT * FROM dead_letters"
        parameters: list[Any] = []
        if reason:
            query += " WHERE reason = ?"
            parameters.append(reason)
        query += " ORDER BY id DESC LIMIT ?"
        parameters.append(limit)
        rows = self._connection.execute(query, parameters).fetchall()
        return [_with_report(row) for row in rows]

    @_locked
    def dead_letter_summaries(
        self, limit: int = 100, reason: str | None = None
    ) -> list[dict[str, Any]]:
        """Lightweight DLQ rows for dashboards: no body, payload or report blob."""
        query = (
            "SELECT id, delivery_id, event_id, route_id, destination, reason, "
            "error, attempts, group_count, error_count, created_at FROM dead_letters"
        )
        parameters: list[Any] = []
        if reason:
            query += " WHERE reason = ?"
            parameters.append(reason)
        query += " ORDER BY id DESC LIMIT ?"
        parameters.append(limit)
        rows = self._connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def dead_letter(self, dead_id: int) -> dict[str, Any] | None:
        """Return one dead letter with its parsed report, or None."""
        row = self._connection.execute(
            "SELECT * FROM dead_letters WHERE id = ?", (dead_id,)
        ).fetchone()
        return _with_report(row) if row else None

    @_locked
    def replay_event(
        self,
        dead_id: int,
        *,
        now: float,
        idempotency_key: str | None = None,
    ) -> tuple[int, bool] | None:
        """Queue a replay and return ``(delivery_id, duplicate)``.

        An idempotency key is scoped to one dead letter; reusing it for another raises
        :class:`ReplayConflict` rather than silently replaying the wrong failure.
        """
        dead = self.dead_letter(dead_id)
        if dead is None:
            return None
        if idempotency_key:
            existing = self._connection.execute(
                "SELECT dead_letter_id, delivery_id FROM replays WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is not None:
                if int(existing["dead_letter_id"]) != dead_id:
                    raise ReplayConflict(idempotency_key)
                return int(existing["delivery_id"]), True
        try:
            with self._connection:
                cursor = self._connection.execute(
                    "INSERT INTO deliveries "
                    "(event_id, route_id, destination, body, payload, status, attempts, "
                    "next_attempt_at) "
                    "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
                    (
                        dead["event_id"],
                        dead["route_id"],
                        dead["destination"],
                        dead["body"],
                        dead["payload"],
                        now,
                    ),
                )
                delivery_id = int(cursor.lastrowid or 0)
                self._connection.execute(
                    "INSERT INTO replays "
                    "(dead_letter_id, delivery_id, idempotency_key, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (dead_id, delivery_id, idempotency_key, now),
                )
        except sqlite3.IntegrityError:
            if not idempotency_key:
                raise
            existing = self._connection.execute(
                "SELECT dead_letter_id, delivery_id FROM replays WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if existing is None:  # pragma: no cover - the unique index guarantees one
                raise
            if int(existing["dead_letter_id"]) != dead_id:
                raise ReplayConflict(idempotency_key) from None
            return int(existing["delivery_id"]), True
        return delivery_id, False

    @_locked
    def replay(self, dead_id: int, *, now: float) -> int | None:
        """Queue the dead letter's stored body for its stored destination again."""
        result = self.replay_event(dead_id, now=now)
        return result[0] if result is not None else None

    @_locked
    def replays(self, dead_id: int) -> list[dict[str, Any]]:
        """Replay history for one dead letter, with the current delivery status."""
        rows = self._connection.execute(
            "SELECT r.id, r.dead_letter_id, r.delivery_id, r.idempotency_key, r.created_at, "
            "d.status, d.attempts, d.last_error "
            "FROM replays r LEFT JOIN deliveries d ON d.id = r.delivery_id "
            "WHERE r.dead_letter_id = ? ORDER BY r.id DESC",
            (dead_id,),
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def resend(self, delivery_id: int, *, now: float) -> int | None:
        """Queue a fresh delivery from a stored delivery's body and destination."""
        row = self.delivery(delivery_id)
        if row is None:
            return None
        cursor = self._connection.execute(
            "INSERT INTO deliveries "
            "(event_id, route_id, destination, body, payload, status, attempts, next_attempt_at) "
            "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?)",
            (
                row["event_id"],
                row["route_id"],
                row["destination"],
                row["body"],
                row["payload"],
                now,
            ),
        )
        self._connection.commit()
        return int(cursor.lastrowid or 0)

    @_locked
    def reject(self, reason: str, *, now: float) -> None:
        """Count one rejected webhook by reason."""
        with self._connection:
            self._connection.execute(
                "INSERT INTO webhook_rejections (reason, count, last_at) VALUES (?, 1, ?) "
                "ON CONFLICT(reason) DO UPDATE SET "
                "count = count + 1, last_at = excluded.last_at",
                (reason, now),
            )

    @_locked
    def rejection_counts(self) -> dict[str, Any]:
        """Return rejected-webhook totals and per-reason counts."""
        rows = self._connection.execute(
            "SELECT reason, count, last_at FROM webhook_rejections ORDER BY reason"
        ).fetchall()
        total = sum(int(row["count"]) for row in rows)
        return {
            "total": total,
            "reasons": {str(row["reason"]): int(row["count"]) for row in rows},
            "last_at": {str(row["reason"]): row["last_at"] for row in rows},
        }

    @_locked
    def lookup(
        self,
        query: str,
        *,
        limit: int = 20,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Search events, deliveries and dead letters by id, delivery, route or reason."""
        needle = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        cap = max(1, min(limit, 200)) + 1
        events = self._connection.execute(
            "SELECT id, delivery, event, received_at FROM events "
            "WHERE delivery LIKE ? ESCAPE '\\' OR event LIKE ? ESCAPE '\\' "
            "OR CAST(id AS TEXT) = ? ORDER BY id DESC LIMIT ? OFFSET ?",
            (needle, needle, query, cap, max(0, offset)),
        ).fetchall()
        deliveries = self._connection.execute(
            "SELECT d.id, d.event_id, d.route_id, d.destination, d.status, d.attempts, "
            "d.last_error, d.next_attempt_at, e.event, e.delivery "
            "FROM deliveries d JOIN events e ON e.id = d.event_id "
            "WHERE e.delivery LIKE ? ESCAPE '\\' OR e.event LIKE ? ESCAPE '\\' "
            "OR d.route_id LIKE ? ESCAPE '\\' OR d.destination LIKE ? ESCAPE '\\' "
            "OR CAST(d.id AS TEXT) = ? ORDER BY d.id DESC LIMIT ? OFFSET ?",
            (needle, needle, needle, needle, query, cap, max(0, offset)),
        ).fetchall()
        dead_letters = self._connection.execute(
            "SELECT dl.id, dl.reason, dl.route_id, dl.event_id, dl.destination, dl.error, "
            "dl.attempts, dl.group_count, dl.error_count, dl.created_at "
            "FROM dead_letters dl LEFT JOIN events e ON e.id = dl.event_id "
            "WHERE dl.route_id LIKE ? ESCAPE '\\' OR dl.reason LIKE ? ESCAPE '\\' "
            "OR dl.destination LIKE ? ESCAPE '\\' OR e.delivery LIKE ? ESCAPE '\\' "
            "OR CAST(dl.event_id AS TEXT) = ? OR CAST(dl.id AS TEXT) = ? "
            "ORDER BY dl.id DESC LIMIT ? OFFSET ?",
            (needle, needle, needle, needle, query, query, cap, max(0, offset)),
        ).fetchall()
        return {
            "query": query,
            "limit": cap - 1,
            "offset": max(0, offset),
            "events": [dict(row) for row in events[: cap - 1]],
            "deliveries": [dict(row) for row in deliveries[: cap - 1]],
            "dead_letters": [dict(row) for row in dead_letters[: cap - 1]],
            "has_more": {
                "events": len(events) > cap - 1,
                "deliveries": len(deliveries) > cap - 1,
                "dead_letters": len(dead_letters) > cap - 1,
            },
        }

    # ------------------------------------------------------------------ dashboard

    @_locked
    def stats(self) -> dict[str, Any]:
        """Counts for the dashboard, in one round trip each."""
        events = self._connection.execute("SELECT COUNT(*) AS n FROM events").fetchone()["n"]
        delivery_rows = self._connection.execute(
            "SELECT status, COUNT(*) AS n FROM deliveries GROUP BY status"
        ).fetchall()
        deliveries = {"pending": 0, "delivered": 0, "dead": 0}
        for row in delivery_rows:
            deliveries[str(row["status"])] = int(row["n"])
        dead = self._connection.execute("SELECT COUNT(*) AS n FROM dead_letters").fetchone()["n"]
        oldest = self._connection.execute(
            "SELECT MIN(next_attempt_at) AS at FROM deliveries WHERE status = 'pending'"
        ).fetchone()["at"]
        return {
            "events": int(events),
            "deliveries": deliveries,
            "dead_letters": int(dead),
            "oldest_pending_at": oldest,
            "rejections": self.rejection_counts(),
        }

    @_locked
    def recent_events(self, limit: int = 25) -> list[dict[str, Any]]:
        """Recent events with counts of delivered, pending and dead deliveries."""
        rows = self._connection.execute(
            "SELECT e.id, e.delivery, e.event, e.received_at, "
            "COUNT(DISTINCT d.route_id) AS routes, "
            "SUM(CASE WHEN d.status = 'delivered' THEN 1 ELSE 0 END) AS delivered, "
            "SUM(CASE WHEN d.status = 'pending' THEN 1 ELSE 0 END) AS pending, "
            "SUM(CASE WHEN d.status = 'dead' THEN 1 ELSE 0 END) AS dead "
            "FROM (SELECT * FROM events ORDER BY id DESC LIMIT ?) e "
            "LEFT JOIN deliveries d ON d.event_id = e.id "
            "GROUP BY e.id ORDER BY e.id DESC",
            (limit,),
        ).fetchall()
        return [dict(row) for row in rows]

    @_locked
    def recent_deliveries(self, limit: int = 25, status: str | None = None) -> list[dict[str, Any]]:
        """Recent deliveries with event metadata, optionally filtered by status."""
        query = (
            "SELECT d.id, d.event_id, d.route_id, d.destination, d.status, d.attempts, "
            "d.next_attempt_at, d.last_error, e.event, e.delivery "
            "FROM deliveries d JOIN events e ON e.id = d.event_id"
        )
        parameters: list[Any] = []
        if status:
            query += " WHERE d.status = ?"
            parameters.append(status)
        query += " ORDER BY d.id DESC LIMIT ?"
        parameters.append(limit)
        rows = self._connection.execute(query, parameters).fetchall()
        return [dict(row) for row in rows]


def _with_report(row: sqlite3.Row) -> dict[str, Any]:
    """Decode the JSON report on a dead-letter row."""
    item = dict(row)
    item["report"] = json.loads(item["report"]) if item.get("report") else None
    return item
