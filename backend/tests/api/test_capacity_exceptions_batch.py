"""GET /power/capacity-exceptions batch path (perf finding F3).

The endpoint used to derive every node's exceptions with the per-node BFS
(`derive_node_capacity_exceptions`) and every equipment item's redundancy with
`equipment_power_summary`, so its query count grew with node count and graph depth.
It now uses the same `load_power_graph_snapshot` batch path as dashboard.py, falling
back to the per-node functions for the whole request when the snapshot is truncated.

`_legacy_capacity_exceptions` below is a verbatim copy of the pre-change endpoint body
(serialized the same way FastAPI serializes `CapacityExceptionOut`). It is the
reference oracle: the endpoint's JSON must equal it exactly (ordering, fields, values)
on a multi-level graph, on both the batch path and the truncated-snapshot fallback."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import event, select

from app.api.v1.power import CapacityExceptionOut
from app.application.power_capacity import (
    derive_node_capacity_exceptions,
    equipment_power_summary,
    load_power_graph_snapshot,
)
from app.domain.identity.models import ManagedAsset
from app.domain.power.models import PowerCapacity, PowerConnection, PowerNode

pytestmark = pytest.mark.asyncio

URL = "/api/v1/power/capacity-exceptions"


async def _legacy_capacity_exceptions(db) -> list[dict]:
    """Pre-change endpoint body, unmodified apart from returning JSON-mode dicts."""
    nodes = (
        await db.execute(
            select(PowerNode.id, PowerNode.label).join(
                PowerCapacity, PowerCapacity.power_node_id == PowerNode.id
            ).where(PowerCapacity.effective_to.is_(None), PowerNode.retired_at.is_(None))
        )
    ).all()
    out: list[CapacityExceptionOut] = []
    for node_id, label in nodes:
        for exc in await derive_node_capacity_exceptions(db, node_id, label):
            out.append(
                CapacityExceptionOut(
                    code=exc.code, severity=exc.severity, power_node_id=exc.power_node_id, label=label,
                    message=exc.message, observed_value=exc.observed_value, threshold=exc.threshold,
                )
            )
    equipment_ids = (
        await db.execute(
            select(PowerNode.owning_asset_id).where(
                PowerNode.node_type == "equipment_power_input", PowerNode.retired_at.is_(None),
                PowerNode.owning_asset_id.isnot(None),
            ).distinct()
        )
    ).scalars().all()
    equipment_ids = [e for e in equipment_ids if e is not None]
    for equipment_id in equipment_ids:
        summary = await equipment_power_summary(db, equipment_id)
        if summary.redundancy_classification == "degraded":
            out.append(
                CapacityExceptionOut(
                    code="REDUNDANCY_DEGRADED", severity="warning", power_node_id=equipment_id,
                    label=str(equipment_id),
                    message="Equipment's redundant power feeds share an upstream dependency or one feed has no active path.",
                    observed_value=None, threshold=None,
                )
            )
        elif summary.redundancy_classification == "single_feed":
            out.append(
                CapacityExceptionOut(
                    code="POWER_PATH_MISSING", severity="info", power_node_id=equipment_id, label=str(equipment_id),
                    message="Equipment has only a single power feed modeled (no redundancy).",
                    observed_value=None, threshold=None,
                )
            )
    return [o.model_dump(mode="json") for o in out]


async def _node(db, label, *, node_type="utility_intake", owning_asset_id=None, retired=False) -> uuid.UUID:
    node = PowerNode(
        node_type=node_type, label=label, owning_asset_id=owning_asset_id,
        retired_at=datetime.now(UTC) if retired else None,
    )
    db.add(node)
    await db.flush()
    return node.id


async def _connect(db, source_id, target_id, feed_label="single"):
    db.add(
        PowerConnection(
            source_node_id=source_id, target_node_id=target_id, connection_type="feed", feed_label=feed_label,
            status="active", version=1, effective_from=datetime.now(UTC),
        )
    )
    await db.flush()


async def _capacity(db, node_id, *, rated=None, configured=None, warning=None, critical=None):
    db.add(
        PowerCapacity(
            power_node_id=node_id, rated_capacity_kw=rated, configured_capacity_kw=configured,
            warning_threshold_pct=warning, critical_threshold_pct=critical, version=1,
            effective_from=datetime.now(UTC),
        )
    )
    await db.flush()


async def _equipment(db) -> uuid.UUID:
    asset = ManagedAsset(asset_type="equipment", asset_tag=f"EQ-{uuid.uuid4().hex[:10]}", lifecycle_status="active")
    db.add(asset)
    await db.flush()
    return asset.id


async def _feed(db, equipment_id, upstream_id, feed_label) -> uuid.UUID:
    feed = await _node(db, f"feed-{feed_label}", node_type="equipment_power_input", owning_asset_id=equipment_id)
    if upstream_id is not None:
        await _connect(db, upstream_id, feed, feed_label=feed_label)
    return feed


async def _build_multi_level_graph(db, prefix: str = "") -> dict[str, uuid.UUID]:
    """Utility -> UPS -> {PDU1, PDU2 (no capacity) -> {RPDU-a, RPDU-b}} plus a
    separate dual-utility pair, a retired branch and a capacity-unknown node.
    Exercises: near-limit (UPS 76%), overload (RPDU-a 120%), CAPACITY_UNKNOWN (PDU1,
    whose only child is a capacity-less feed, and the no-rating node), a retired node
    with a capacity record (must be filtered), degraded dual feed (shared UPS),
    healthy dual feed, single feed, and an unconnected single feed."""
    ids: dict[str, uuid.UUID] = {}
    ids["utility"] = await _node(db, f"{prefix}utility")
    ids["ups"] = await _node(db, f"{prefix}ups")
    ids["pdu1"] = await _node(db, f"{prefix}pdu1")
    ids["pdu2"] = await _node(db, f"{prefix}pdu2")
    ids["rpdu_a"] = await _node(db, f"{prefix}rpdu-a")
    ids["rpdu_b"] = await _node(db, f"{prefix}rpdu-b")
    ids["load_x"] = await _node(db, f"{prefix}load-x")
    await _connect(db, ids["utility"], ids["ups"])
    await _connect(db, ids["ups"], ids["pdu1"])
    await _connect(db, ids["ups"], ids["pdu2"])
    await _connect(db, ids["pdu2"], ids["rpdu_a"])
    await _connect(db, ids["pdu2"], ids["rpdu_b"])
    await _connect(db, ids["rpdu_a"], ids["load_x"])
    await _capacity(db, ids["utility"], rated=100)
    await _capacity(db, ids["ups"], rated=60, configured=50, warning=70, critical=90)
    await _capacity(db, ids["pdu1"], rated=20)
    await _capacity(db, ids["rpdu_a"], rated=10)
    await _capacity(db, ids["rpdu_b"], rated=8)
    await _capacity(db, ids["load_x"], rated=12)

    ids["utility2"] = await _node(db, f"{prefix}utility2")
    ids["utility3"] = await _node(db, f"{prefix}utility3")
    await _capacity(db, ids["utility2"], rated=40)
    ids["retired"] = await _node(db, f"{prefix}retired", retired=True)
    await _capacity(db, ids["retired"], rated=1)
    await _connect(db, ids["utility2"], ids["retired"])
    ids["retired_child"] = await _node(db, f"{prefix}retired-child")
    await _capacity(db, ids["retired_child"], rated=99)
    await _connect(db, ids["retired"], ids["retired_child"])
    ids["unrated"] = await _node(db, f"{prefix}unrated")
    await _capacity(db, ids["unrated"])

    ids["eq_degraded"] = await _equipment(db)
    await _feed(db, ids["eq_degraded"], ids["pdu1"], "A")
    await _feed(db, ids["eq_degraded"], ids["rpdu_b"], "B")
    ids["eq_healthy"] = await _equipment(db)
    await _feed(db, ids["eq_healthy"], ids["utility2"], "A")
    await _feed(db, ids["eq_healthy"], ids["utility3"], "B")
    ids["eq_single"] = await _equipment(db)
    await _feed(db, ids["eq_single"], ids["utility3"], "A")
    ids["eq_unconnected"] = await _equipment(db)
    await _feed(db, ids["eq_unconnected"], None, "A")
    await db.commit()
    return ids


async def _count_queries(db_engine, coro):
    count = 0

    def _before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        nonlocal count
        count += 1

    event.listen(db_engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    try:
        result = await coro
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", _before_cursor_execute)
    return count, result


def _spy_per_node_path(monkeypatch) -> dict[str, int]:
    """Counts calls the endpoint makes into the per-node functions."""
    import app.api.v1.power as power_api

    calls = {"derive": 0, "summary": 0}
    real_derive = power_api.derive_node_capacity_exceptions
    real_summary = power_api.equipment_power_summary

    async def derive(*args, **kwargs):
        calls["derive"] += 1
        return await real_derive(*args, **kwargs)

    async def summary(*args, **kwargs):
        calls["summary"] += 1
        return await real_summary(*args, **kwargs)

    monkeypatch.setattr(power_api, "derive_node_capacity_exceptions", derive)
    monkeypatch.setattr(power_api, "equipment_power_summary", summary)
    return calls


async def test_batch_path_matches_legacy_on_multi_level_graph(client, auth_headers, db_session, monkeypatch):
    headers = await auth_headers("DCIM Manager")
    ids = await _build_multi_level_graph(db_session)
    calls = _spy_per_node_path(monkeypatch)

    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    body = r.json()
    assert calls == {"derive": 0, "summary": 0}, "batch path must not call the per-node functions"

    expected = await _legacy_capacity_exceptions(db_session)
    assert body == expected

    by_node = {(e["code"], e["power_node_id"]) for e in body}
    assert ("CAPACITY_NEAR_LIMIT", str(ids["ups"])) in by_node
    assert ("CAPACITY_OVERLOAD", str(ids["rpdu_a"])) in by_node
    assert ("CAPACITY_UNKNOWN", str(ids["pdu1"])) in by_node
    assert ("CAPACITY_UNKNOWN", str(ids["unrated"])) in by_node
    assert ("REDUNDANCY_DEGRADED", str(ids["eq_degraded"])) in by_node
    assert ("POWER_PATH_MISSING", str(ids["eq_single"])) in by_node
    assert ("POWER_PATH_MISSING", str(ids["eq_unconnected"])) in by_node
    reported = {e["power_node_id"] for e in body}
    assert str(ids["retired"]) not in reported, "retired nodes must stay filtered out"
    assert str(ids["eq_healthy"]) not in reported
    near = next(e for e in body if e["code"] == "CAPACITY_NEAR_LIMIT" and e["power_node_id"] == str(ids["ups"]))
    assert near["observed_value"] == pytest.approx(76.0)
    assert near["threshold"] == 70.0
    assert near["label"] == "ups"


async def test_truncated_snapshot_falls_back_to_per_node_path(client, auth_headers, db_session, monkeypatch):
    import app.application.power_capacity as power_capacity

    headers = await auth_headers("DCIM Manager")
    await _build_multi_level_graph(db_session)
    monkeypatch.setattr(power_capacity, "MAX_BATCH_GRAPH_EDGES", 3)
    assert (await load_power_graph_snapshot(db_session)).truncated, "test setup must force truncation"
    calls = _spy_per_node_path(monkeypatch)

    r = await client.get(URL, headers=headers)
    assert r.status_code == 200, r.text
    assert calls["derive"] > 0 and calls["summary"] > 0, "truncated snapshot must use the per-node fallback"
    assert r.json() == await _legacy_capacity_exceptions(db_session)


async def test_query_count_is_constant_in_graph_size(client, auth_headers, db_session, db_engine):
    headers = await auth_headers("DCIM Manager")
    await _build_multi_level_graph(db_session, prefix="a-")

    small_count, r_small = await _count_queries(db_engine, client.get(URL, headers=headers))
    assert r_small.status_code == 200
    legacy_small, _ = await _count_queries(db_engine, _legacy_capacity_exceptions(db_session))

    for i in range(4):
        await _build_multi_level_graph(db_session, prefix=f"b{i}-")
    large_count, r_large = await _count_queries(db_engine, client.get(URL, headers=headers))
    assert r_large.status_code == 200
    legacy_large, legacy_body = await _count_queries(db_engine, _legacy_capacity_exceptions(db_session))
    assert r_large.json() == legacy_body

    assert large_count == small_count, (
        f"query count must not depend on graph size: {small_count} (1 graph) vs {large_count} (5 graphs)"
    )
    assert large_count < legacy_large, f"batched {large_count} queries vs legacy {legacy_large}"
    print(f"capacity-exceptions queries: batched {small_count}/{large_count}, legacy {legacy_small}/{legacy_large}")
