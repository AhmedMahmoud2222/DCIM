from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest

from edge_collector.config import CollectorConfig
from edge_collector.queue import (
    MIGRATIONS,
    QueueCorruptionError,
    QueueRecord,
    SQLiteQueue,
)

TEST_NOW = datetime(2026, 9, 18, tzinfo=UTC)


def record(identifier: str, at: datetime | None = None) -> QueueRecord:
    return QueueRecord(
        record_id=identifier,
        occurred_at=at or TEST_NOW,
        payload={"metric": "temperature_c", "value": 21.5, "source": identifier},
    )


def queue_at(tmp_path, **overrides) -> SQLiteQueue:
    return SQLiteQueue(CollectorConfig(database_path=tmp_path / "queue.sqlite3", **overrides), clock=lambda: TEST_NOW)


def test_restart_preserves_unacknowledged_records(tmp_path):
    """Removing the process must not remove a collected, unsent observation."""
    path = tmp_path / "queue.sqlite3"
    queue = SQLiteQueue(CollectorConfig(database_path=path), clock=lambda: TEST_NOW)
    queue.enqueue(record("first"))
    queue.close()

    reopened = SQLiteQueue(CollectorConfig(database_path=path), clock=lambda: TEST_NOW)

    assert [item.record_id for item in reopened.list_due(datetime(2026, 9, 19, tzinfo=UTC))] == ["first"]


def test_acknowledge_removes_only_the_accepted_subset(tmp_path):
    """A partial central ACK must not discard sibling rows from a batch."""
    queue = queue_at(tmp_path)
    queue.enqueue(record("accepted"))
    queue.enqueue(record("unacknowledged"))

    removed = queue.acknowledge(["accepted"])

    assert removed == 1
    assert [item.record_id for item in queue.list_due(datetime(2026, 9, 19, tzinfo=UTC))] == ["unacknowledged"]


def test_capped_queue_drops_oldest_and_exposes_the_loss(tmp_path):
    """A full WAN buffer keeps the freshest record while surfacing the local drop."""
    queue = queue_at(tmp_path, max_records=1)
    queue.enqueue(record("older", datetime(2026, 9, 18, tzinfo=UTC)))
    queue.enqueue(record("newer", datetime(2026, 9, 18, 0, 1, tzinfo=UTC)))

    metrics = queue.metrics()

    assert [item.record_id for item in queue.list_due(datetime(2026, 9, 19, tzinfo=UTC))] == ["newer"]
    assert metrics.count == 1
    assert metrics.dropped == 1


def test_retention_expiry_deletes_stale_records_and_exposes_expiry(tmp_path):
    """Expired telemetry is not sent late enough to misrepresent current operations."""
    queue = queue_at(tmp_path, retention_seconds=60)
    queue.enqueue(record("stale", datetime(2026, 9, 18, tzinfo=UTC)))

    due = queue.list_due(datetime(2026, 9, 18, 0, 2, tzinfo=UTC))

    assert due == []
    assert queue.metrics().expired == 1


def test_corrupt_database_fails_closed_with_integrity_diagnostics(tmp_path):
    """A damaged local database cannot be silently replaced or used for sends."""
    path = tmp_path / "queue.sqlite3"
    path.write_bytes(b"this is not a sqlite database")

    with pytest.raises(QueueCorruptionError, match="integrity") as error:
        SQLiteQueue(CollectorConfig(database_path=path))

    assert error.value.diagnostic["database_path"] == str(path)
    assert error.value.diagnostic["check"] == "integrity_check"


def test_retry_defers_only_selected_records_and_tracks_attempts(tmp_path):
    """A transient failure must remain durable and invisible until its retry time."""
    queue = queue_at(tmp_path)
    now = datetime(2026, 9, 18, tzinfo=UTC)
    queue.enqueue(record("retry", now))
    queue.enqueue(record("ready", now))

    queue.mark_retry(["retry"], now=now, delay_seconds=30)

    assert [item.record_id for item in queue.list_due(now)] == ["ready"]
    assert {item.record_id for item in queue.list_due(now + timedelta(seconds=30))} == {"retry", "ready"}
    assert queue.metrics().retries == 1


def _legacy_enqueue(queue: SQLiteQueue, item: QueueRecord) -> bool:
    """The per-record enqueue() algorithm before batching, kept as an independent reference."""
    connection = queue._connection
    payload_json = json.dumps(item.payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    payload_bytes = len(payload_json.encode("utf-8"))
    now = queue._clock()
    connection.execute("BEGIN IMMEDIATE")
    try:
        cutoff = (now - timedelta(seconds=queue.config.retention_seconds)).astimezone(UTC).isoformat()
        expired = connection.execute("DELETE FROM queue_records WHERE occurred_at < ?", (cutoff,)).rowcount
        if expired:
            connection.execute("UPDATE queue_counters SET value = value + ? WHERE name = 'expired'", (expired,))
        if connection.execute("SELECT 1 FROM queue_records WHERE record_id = ?", (item.record_id,)).fetchone():
            connection.execute("COMMIT")
            return False
        if payload_bytes > queue.config.max_bytes:
            connection.execute("UPDATE queue_counters SET value = value + 1 WHERE name = 'dropped'")
            connection.execute("COMMIT")
            return False
        while True:
            count, byte_count = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(payload_bytes), 0) FROM queue_records"
            ).fetchone()
            if count < queue.config.max_records and byte_count + payload_bytes <= queue.config.max_bytes:
                break
            oldest = connection.execute(
                "SELECT record_id FROM queue_records ORDER BY occurred_at, record_id LIMIT 1"
            ).fetchone()
            if oldest is None:
                break
            connection.execute("DELETE FROM queue_records WHERE record_id = ?", (oldest[0],))
            connection.execute("UPDATE queue_counters SET value = value + 1 WHERE name = 'dropped'")
        occurred_at = item.occurred_at.astimezone(UTC).isoformat() if item.occurred_at.tzinfo else None
        if occurred_at is None:
            raise ValueError("timestamps must be timezone-aware")
        connection.execute(
            """INSERT INTO queue_records
               (record_id, occurred_at, payload_json, payload_bytes, attempts, next_attempt_at, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            (item.record_id, occurred_at, payload_json, payload_bytes, item.attempts, occurred_at,
             now.astimezone(UTC).isoformat()),
        )
    except BaseException:
        connection.execute("ROLLBACK")
        raise
    connection.execute("COMMIT")
    return True


def _snapshot(queue: SQLiteQueue):
    rows = queue._connection.execute("SELECT * FROM queue_records ORDER BY record_id").fetchall()
    counters = dict(queue._connection.execute("SELECT name, value FROM queue_counters").fetchall())
    return rows, counters


def _mixed_batch() -> list[QueueRecord]:
    """Duplicates, oversize payloads, stale rows, out-of-order times, and enough volume to force eviction."""
    base = TEST_NOW - timedelta(minutes=30)
    items = []
    for index in range(60):
        at = base + timedelta(seconds=(index * 37) % 600)
        payload = {"source": f"s{index}", "pad": "x" * (index % 7) * 10}
        if index % 11 == 0:
            at = TEST_NOW - timedelta(hours=2)  # older than retention: inserted, then expired by the next record
        if index % 13 == 0:
            payload = {"pad": "y" * 400}  # larger than max_bytes: dropped without eviction
        record_id = f"r{index % 45}"  # ids 45..59 repeat earlier ids
        items.append(QueueRecord(record_id, at, payload, attempts=index % 3))
    items.append(QueueRecord("last-stale", TEST_NOW - timedelta(hours=3), {"source": "tail"}))
    return items


@pytest.mark.parametrize("seeded", [False, True])
@pytest.mark.parametrize("limits", [{"max_records": 8, "max_bytes": 300}, {"max_records": 10_000}, {"max_bytes": 600}])
def test_enqueue_many_matches_per_record_enqueue(tmp_path, seeded, limits):
    """One batched transaction must leave the same rows, drops, expiries and results as N single enqueues."""
    config = {"retention_seconds": 3600, **limits}
    seed = [QueueRecord(f"seed{i}", TEST_NOW - timedelta(minutes=50 - i), {"seed": i}) for i in range(6)]
    seed.append(QueueRecord("r3", TEST_NOW - timedelta(minutes=5), {"seed": "dup"}))
    seed.append(QueueRecord("old-seed", TEST_NOW - timedelta(hours=5), {"seed": "old"}))
    queues = {}
    for name in ("reference", "loop", "batch"):
        (tmp_path / name).mkdir()
        queues[name] = SQLiteQueue(
            CollectorConfig(database_path=tmp_path / name / "queue.sqlite3", **config), clock=lambda: TEST_NOW
        )
        if seeded:
            for item in seed:
                _legacy_enqueue(queues[name], item)

    batch = _mixed_batch()
    expected = [_legacy_enqueue(queues["reference"], item) for item in batch]
    looped = [queues["loop"].enqueue(item) for item in batch]
    batched = queues["batch"].enqueue_many(batch)

    assert batched == looped == expected
    reference = _snapshot(queues["reference"])
    assert _snapshot(queues["loop"]) == reference
    assert _snapshot(queues["batch"]) == reference
    assert reference[1]["expired"] > 0
    assert (reference[1]["dropped"] > 0) == (limits != {"max_records": 10_000})


def test_enqueue_many_commits_the_prefix_before_an_invalid_record(tmp_path):
    """A failing record behaves as it would in a loop: earlier records stay, the error surfaces, later ones are not written."""
    naive = datetime(2026, 9, 18)
    batch = [record("a"), record("b"), QueueRecord("b", naive, {}), QueueRecord("c", naive, {}), record("d")]
    reference_queue = SQLiteQueue(CollectorConfig(database_path=tmp_path / "ref.sqlite3"), clock=lambda: TEST_NOW)
    batch_queue = SQLiteQueue(CollectorConfig(database_path=tmp_path / "batch.sqlite3"), clock=lambda: TEST_NOW)

    results = []
    with pytest.raises(ValueError, match="timezone-aware"):
        for item in batch:
            results.append(_legacy_enqueue(reference_queue, item))
    with pytest.raises(ValueError, match="timezone-aware"):
        batch_queue.enqueue_many(batch)

    assert results == [True, True, False]  # a duplicate is reported before its timestamp is validated
    assert _snapshot(batch_queue) == _snapshot(reference_queue)
    assert batch_queue.enqueue_many([]) == []


def test_expiry_delete_uses_the_occurred_at_index(tmp_path):
    """Retention expiry runs on every enqueue and must not scan the whole table."""
    queue = queue_at(tmp_path)
    plan = queue._connection.execute(
        "EXPLAIN QUERY PLAN DELETE FROM queue_records WHERE occurred_at < ?", ("2026-09-18T00:00:00+00:00",)
    ).fetchall()
    details = " ".join(row[-1] for row in plan)

    assert details.startswith("SEARCH queue_records USING") and "ix_queue_records_occurred_at" in details


def test_existing_version_one_database_is_migrated_in_place(tmp_path):
    """A queue created before migration 002 keeps its rows and gains the index and version marker."""
    path = tmp_path / "queue.sqlite3"
    connection = sqlite3.connect(path)
    for statement in MIGRATIONS[0][1].read_text(encoding="utf-8").split(";"):
        if statement.strip():
            connection.execute(statement)
    connection.execute("INSERT INTO schema_migrations(version, applied_at) VALUES (1, '2026-01-01T00:00:00+00:00')")
    connection.execute(
        "INSERT INTO queue_records VALUES ('kept', ?, '{}', 2, 0, ?, ?)",
        (TEST_NOW.isoformat(), TEST_NOW.isoformat(), TEST_NOW.isoformat()),
    )
    connection.commit()
    connection.close()

    queue = SQLiteQueue(CollectorConfig(database_path=path), clock=lambda: TEST_NOW)

    versions = [row[0] for row in queue._connection.execute("SELECT version FROM schema_migrations ORDER BY version")]
    indexes = {row[1] for row in queue._connection.execute("PRAGMA index_list(queue_records)")}
    assert versions == [version for version, _ in MIGRATIONS] == [1, 2]
    assert "ix_queue_records_occurred_at" in indexes
    assert queue.metrics().count == 1
