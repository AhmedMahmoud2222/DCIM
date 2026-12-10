from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .config import CollectorConfig

_MIGRATIONS_DIR = Path(__file__).with_name("migrations")
# Numbered, append-only migrations. Each file is idempotent and is re-run on every open.
MIGRATIONS: tuple[tuple[int, Path], ...] = (
    (1, _MIGRATIONS_DIR / "001_initial.sql"),
    (2, _MIGRATIONS_DIR / "002_queue_records_occurred_at_index.sql"),
)
MIGRATION_VERSION = MIGRATIONS[-1][0]


class QueueCorruptionError(RuntimeError):
    """The durable queue cannot safely be opened."""

    def __init__(self, diagnostic: dict[str, str]) -> None:
        self.diagnostic = diagnostic
        super().__init__("queue integrity check failed")


@dataclass(frozen=True, slots=True)
class QueueRecord:
    record_id: str
    occurred_at: datetime
    payload: Mapping[str, Any]
    attempts: int = 0


@dataclass(frozen=True, slots=True)
class QueueMetrics:
    count: int
    bytes: int
    oldest_at: datetime | None
    dropped: int
    retries: int
    expired: int


class SQLiteQueue:
    """A transactionally bounded SQLite queue for unacknowledged observations."""

    def __init__(self, config: CollectorConfig, *, clock: Callable[[], datetime] | None = None) -> None:
        self.config = config
        self._clock = clock or _utc_now
        self.config.database_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._connection = sqlite3.connect(str(config.database_path), isolation_level=None)
            self._connection.execute("PRAGMA journal_mode=WAL")
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._migrate()
            check = self._connection.execute("PRAGMA integrity_check").fetchone()[0]
            if check != "ok":
                raise sqlite3.DatabaseError(str(check))
        except sqlite3.DatabaseError as error:
            try:
                self._connection.close()
            except AttributeError:
                pass
            raise QueueCorruptionError(
                {
                    "database_path": str(config.database_path),
                    "check": "integrity_check",
                    "result": "failed",
                }
            ) from error

    def close(self) -> None:
        self._connection.close()

    def enqueue(self, record: QueueRecord) -> bool:
        return self.enqueue_many((record,))[0]

    def enqueue_many(self, records: Iterable[QueueRecord]) -> list[bool]:
        """Enqueue records in one transaction, with the same outcome as calling enqueue() for each in order.

        Returns one flag per record, as enqueue() would. The clock is read once for the batch. If a record
        raises, the records before it are committed and the error is re-raised, as a loop would.
        """
        prepared: list[tuple[QueueRecord, str, int, str | None, Exception | None]] = []
        failure: Exception | None = None
        try:
            for record in records:
                payload_json = json.dumps(record.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                try:
                    occurred_at, invalid = _as_storage_time(record.occurred_at), None
                except Exception as error:  # noqa: BLE001 - enqueue() only raises this after its duplicate check
                    occurred_at, invalid = None, error
                prepared.append((record, payload_json, len(payload_json.encode("utf-8")), occurred_at, invalid))
        except Exception as error:  # noqa: BLE001 - re-raised below after committing the valid prefix
            failure = error
        if not prepared:
            if failure is not None:
                raise failure
            return []
        now = self._clock()
        cutoff = _as_storage_time(now - timedelta(seconds=self.config.retention_seconds))
        created_at = _as_storage_time(now)
        results: list[bool] = []
        with self._transaction():
            self._expire(now)
            count, byte_count = self._connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM queue_records"
            ).fetchone()
            # enqueue() expires before every record, so a record inserted here that is already past retention
            # is expired when the next record arrives. Only such a record can newly fall behind the fixed cutoff.
            stale_record_id: str | None = None
            for record, payload_json, payload_bytes, occurred_at, invalid in prepared:
                if invalid is not None and (
                    record.record_id == stale_record_id or not self._contains(record.record_id)
                ):
                    # enqueue() would roll this record back entirely, including its expiry pass.
                    failure = invalid
                    break
                if stale_record_id is not None:
                    removed = self._connection.execute(
                        "SELECT payload_bytes FROM queue_records WHERE record_id = ?", (stale_record_id,)
                    ).fetchone()
                    if removed is not None:
                        self._connection.execute("DELETE FROM queue_records WHERE record_id = ?", (stale_record_id,))
                        self._increment_counter("expired")
                        count, byte_count = count - 1, byte_count - removed[0]
                    stale_record_id = None
                if self._contains(record.record_id):
                    results.append(False)
                    continue
                if payload_bytes > self.config.max_bytes:
                    self._increment_counter("dropped")
                    results.append(False)
                    continue
                count, byte_count = self._evict_for(payload_bytes, count, byte_count)
                self._connection.execute(
                    """INSERT INTO queue_records
                       (record_id, occurred_at, payload_json, payload_bytes, attempts, next_attempt_at, created_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (record.record_id, occurred_at, payload_json, payload_bytes, record.attempts, occurred_at, created_at),
                )
                count, byte_count = count + 1, byte_count + payload_bytes
                if occurred_at < cutoff:
                    stale_record_id = record.record_id
                results.append(True)
        if failure is not None:
            raise failure
        return results

    def list_due(self, now: datetime, limit: int = 500) -> list[QueueRecord]:
        if limit < 1:
            raise ValueError("limit must be at least 1")
        with self._transaction():
            self._expire(now)
            rows = self._connection.execute(
                """SELECT record_id, occurred_at, payload_json, attempts FROM queue_records
                   WHERE next_attempt_at <= ?
                   ORDER BY occurred_at, record_id LIMIT ?""",
                (_as_storage_time(now), limit),
            ).fetchall()
        return [
            QueueRecord(row[0], _from_storage_time(row[1]), json.loads(row[2]), row[3])
            for row in rows
        ]

    def acknowledge(self, record_ids: Iterable[str]) -> int:
        identifiers = tuple(dict.fromkeys(record_ids))
        if not identifiers:
            return 0
        with self._transaction():
            cursor = self._connection.executemany(
                "DELETE FROM queue_records WHERE record_id = ?", ((identifier,) for identifier in identifiers)
            )
        return cursor.rowcount

    def mark_retry(self, record_ids: Iterable[str], *, now: datetime, delay_seconds: float) -> int:
        if delay_seconds < 0:
            raise ValueError("delay_seconds cannot be negative")
        retry_at = now + timedelta(seconds=delay_seconds)
        return self.mark_retry_many((identifier, retry_at) for identifier in record_ids)

    def mark_retry_many(self, retries: Iterable[tuple[str, datetime]]) -> int:
        """Defer each record to its own next attempt time in one transaction (first time wins for a repeated id)."""
        schedule: dict[str, str] = {}
        for identifier, retry_at in retries:
            schedule.setdefault(identifier, _as_storage_time(retry_at))
        if not schedule:
            return 0
        with self._transaction():
            cursor = self._connection.executemany(
                """UPDATE queue_records
                   SET attempts = attempts + 1, next_attempt_at = ?
                   WHERE record_id = ?""",
                ((retry_at, identifier) for identifier, retry_at in schedule.items()),
            )
            self._increment_counter("retries", cursor.rowcount)
        return cursor.rowcount

    def metrics(self) -> QueueMetrics:
        row = self._connection.execute(
            "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0), MIN(occurred_at) FROM queue_records"
        ).fetchone()
        counters = dict(self._connection.execute("SELECT name, value FROM queue_counters").fetchall())
        return QueueMetrics(
            count=row[0], bytes=row[1], oldest_at=_from_storage_time(row[2]) if row[2] else None,
            dropped=counters.get("dropped", 0), retries=counters.get("retries", 0), expired=counters.get("expired", 0),
        )

    def _migrate(self) -> None:
        with self._transaction():
            # sqlite3.executescript() commits an active transaction before it
            # runs. Execute this deliberately simple, versioned migration one
            # statement at a time so schema creation is atomic too.
            for _, migration_file in MIGRATIONS:
                for statement in migration_file.read_text(encoding="utf-8").split(";"):
                    if statement.strip():
                        self._connection.execute(statement)
            self._connection.execute(
                "CREATE TABLE IF NOT EXISTS queue_counters (name TEXT PRIMARY KEY, value INTEGER NOT NULL)"
            )
            for name in ("dropped", "retries", "expired"):
                self._connection.execute("INSERT OR IGNORE INTO queue_counters(name, value) VALUES (?, 0)", (name,))
            applied_at = _as_storage_time(_utc_now())
            for version, _ in MIGRATIONS:
                self._connection.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)", (version, applied_at)
                )

    def _expire(self, now: datetime) -> int:
        cutoff = _as_storage_time(now - timedelta(seconds=self.config.retention_seconds))
        cursor = self._connection.execute("DELETE FROM queue_records WHERE occurred_at < ?", (cutoff,))
        self._increment_counter("expired", cursor.rowcount)
        return cursor.rowcount

    def _contains(self, record_id: str) -> bool:
        return self._connection.execute("SELECT 1 FROM queue_records WHERE record_id = ?", (record_id,)).fetchone() is not None

    def _evict_for(self, incoming_bytes: int, count: int, byte_count: int) -> tuple[int, int]:
        """Drop oldest records until the incoming one fits; returns the updated (count, bytes)."""
        while count >= self.config.max_records or byte_count + incoming_bytes > self.config.max_bytes:
            oldest = self._connection.execute(
                "SELECT record_id, payload_bytes FROM queue_records ORDER BY occurred_at, record_id LIMIT 1"
            ).fetchone()
            if oldest is None:
                break
            self._connection.execute("DELETE FROM queue_records WHERE record_id = ?", (oldest[0],))
            self._increment_counter("dropped")
            count, byte_count = count - 1, byte_count - oldest[1]
        return count, byte_count

    def _increment_counter(self, name: str, amount: int = 1) -> None:
        if amount:
            self._connection.execute("UPDATE queue_counters SET value = value + ? WHERE name = ?", (amount, name))

    def _transaction(self):
        return _Transaction(self._connection)


class _Transaction:
    def __init__(self, connection: sqlite3.Connection) -> None:
        self.connection = connection

    def __enter__(self) -> None:
        self.connection.execute("BEGIN IMMEDIATE")

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.connection.execute("ROLLBACK" if exc_type else "COMMIT")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_storage_time(value: datetime) -> str:
    if value.tzinfo is None:
        raise ValueError("timestamps must be timezone-aware")
    return value.astimezone(UTC).isoformat()


def _from_storage_time(value: str) -> datetime:
    return datetime.fromisoformat(value).astimezone(UTC)
