"""Query-count guards for the collector telemetry batch and the discovery plan.

Telemetry: the assignment lookup is one query per batch (not per record) and an accepted reading is taken from the
INSERT ... RETURNING row, never re-fetched. Discovery plan: the profile-derived plan is resolved once per device profile
per request, and the response is identical to resolving it once per integration.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import event, select

from app.api.v1.collectors import PlanIntegrationOut
from app.application.network.profile_service import build_plan
from app.domain.integration.models import CollectorAssignment, Integration
from app.domain.telemetry.models import IntegrationMetricMapping, TelemetryReading
from tests.api._network_helpers import collector_with_integration, create_device, create_vendor, signed_get
from tests.api._phase8_helpers import create_integration, register_collector, sign_request


async def _statements(db_engine, coro) -> tuple[object, list[str]]:
    seen: list[str] = []

    def observe(conn, cursor, statement, parameters, context, executemany):
        seen.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", observe)
    try:
        result = await coro
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", observe)
    return result, seen


async def _telemetry_setup(client, auth_headers, db_session):
    headers = await auth_headers("DCIM Manager")
    collector = await register_collector(client, headers)
    await client.post(f"/api/v1/collectors/{collector['id']}/capabilities", json={"protocol_codes": ["icmp"]}, headers=headers)
    integration = await create_integration(client, headers, integration_type="icmp")
    assigned = await client.post(
        f"/api/v1/collectors/{collector['id']}/assignments", json={"integration_id": integration["id"]}, headers=headers
    )
    assert assigned.status_code == 201, assigned.text
    unassigned = await create_integration(client, headers, integration_type="icmp")
    db_session.add(IntegrationMetricMapping(
        id=uuid.uuid4(), integration_id=uuid.UUID(integration["id"]), source_identifier="sensor",
        canonical_metric="temperature_c", unit="degC", scale=1, registry_version="1",
    ))
    await db_session.commit()
    return collector, integration, unassigned


def _records(integration_id: str, prefix: str, count: int) -> list[dict]:
    base = datetime.now(UTC)
    return [
        {
            "dedup_key": f"{prefix}-{i}", "integration_id": integration_id, "external_identifier": "ext",
            "source_identifier": "sensor", "occurred_at": (base + timedelta(seconds=i)).isoformat(),
            "value": 20.125 + i, "value_text": f"{20.125 + i}",
        }
        for i in range(count)
    ]


async def _post_telemetry(client, collector, records):
    raw = json.dumps({"records": records}).encode()
    headers = sign_request(secret=collector["secret"], collector_id=uuid.UUID(collector["id"]), raw_body=raw)
    headers["Content-Type"] = "application/json"
    return await client.post(f"/api/v1/collectors/{collector['id']}/telemetry", content=raw, headers=headers)


async def test_telemetry_batch_assignment_lookup_does_not_scale_with_record_count(
    client, auth_headers, db_session, db_engine, record_property,
):
    collector, integration, unassigned = await _telemetry_setup(client, auth_headers, db_session)

    async def run(prefix: str, count: int):
        records = _records(integration["id"], prefix, count)
        # An unassigned integration in the middle of the batch is still rejected per record, in order.
        records.insert(1, _records(unassigned["id"], f"{prefix}-foreign", 1)[0])
        response, statements = await _statements(db_engine, _post_telemetry(client, collector, records))
        assert response.status_code == 200, response.text
        acks = response.json()["results"]
        assert [ack["dedup_key"] for ack in acks] == [record["dedup_key"] for record in records]
        assert [(ack["status"], ack.get("error")) for ack in acks] == (
            [("accepted", None), ("rejected", "NOT_ASSIGNED")] + [("accepted", None)] * (count - 1)
        )
        return statements

    small = await run("small", 1)
    large = await run("large", 12)

    def assignment_queries(statements):
        return [s for s in statements if "collector_assignment" in s]

    assert len(assignment_queries(large)) == len(assignment_queries(small)), (
        "collector_assignment lookups grew with the number of records in the batch"
    )
    refetches = [
        s for s in small + large
        if s.lstrip().upper().startswith("SELECT") and "FROM telemetry_reading" in s and "WHERE telemetry_reading.id =" in s
    ]
    # Accepted readings: 1 + 12. ingest_reading no longer re-fetches its own insert (it used to: two lookups per
    # record). The one remaining lookup per record is the latest-status projection's own `db.get`, which runs after
    # ingest_reading has returned and the weakly referenced identity-map entry may be gone.
    assert len(refetches) <= 13, f"{len(refetches)} primary-key re-fetches for 13 accepted readings"
    record_property("queries_per_extra_record", (len(large) - len(small)) / 11)

    # The persisted rows carry exactly what the batch sent (the RETURNING row is the stored row).
    rows = (await db_session.execute(
        select(TelemetryReading).where(TelemetryReading.integration_id == uuid.UUID(integration["id"]))
    )).scalars().all()
    assert sorted(row.raw_value_text for row in rows) == sorted(
        r["value_text"] for r in _records(integration["id"], "x", 1) + _records(integration["id"], "x", 12)
    )
    assert {row.collector_id for row in rows} == {uuid.UUID(collector["id"])}

    # A retry of the same batch still answers "duplicate" for stored records.
    retry = await _post_telemetry(client, collector, _records(integration["id"], "small", 1))
    assert [ack["status"] for ack in retry.json()["results"]] == ["duplicate"]


async def _assign_more(client, headers, collector, count, device_profile_id=None):
    for _ in range(count):
        extra = {"device_profile_id": device_profile_id} if device_profile_id else {}
        integration = await create_integration(
            client, headers, integration_type="snmp", target_host=f"192.0.2.{uuid.uuid4().int % 200 + 1}", **extra,
        )
        assigned = await client.post(
            f"/api/v1/collectors/{collector['id']}/assignments", json={"integration_id": integration["id"]}, headers=headers
        )
        assert assigned.status_code == 201, assigned.text


async def _expected_plan(db_session, collector_id: str) -> list[dict]:
    """The pre-memoization response: every integration resolves its own plan."""
    rows = (await db_session.execute(
        select(Integration)
        .join(CollectorAssignment, CollectorAssignment.integration_id == Integration.id)
        .where(
            CollectorAssignment.collector_id == uuid.UUID(collector_id), CollectorAssignment.effective_to.is_(None),
            Integration.enabled.is_(True), Integration.integration_type == "snmp",
        )
        .order_by(Integration.name)
    )).scalars().all()
    out = []
    for integration in rows:
        config = integration.config or {}
        out.append(PlanIntegrationOut(
            integration_id=integration.id, target_host=integration.target_host, target_port=integration.target_port,
            snmp_version=config.get("version"), snmpv3=config.get("snmpv3"),
            poll_interval_seconds=integration.poll_interval_seconds,
            plan=await build_plan(db_session, integration.device_profile_id) if integration.device_profile_id else None,
        ).model_dump(mode="json"))
    return out


async def test_discovery_plan_queries_do_not_scale_with_integrations_sharing_a_profile(
    client, auth_headers, db_session, db_engine, record_property,
):
    headers = await auth_headers("Administrator")
    vendor = await create_vendor(client, headers)
    shared = await create_device(client, headers, vendor["id"])
    collector, _first = await collector_with_integration(
        client, headers, integration_type="snmp", device_profile_id=shared["id"],
    )

    one, one_statements = await _statements(db_engine, signed_get(client, collector, "discovery-plan"))
    assert one.status_code == 200, one.text
    assert len(one.json()) == 1

    await _assign_more(client, headers, collector, 7, shared["id"])
    many, many_statements = await _statements(db_engine, signed_get(client, collector, "discovery-plan"))
    assert many.status_code == 200, many.text
    assert len(many.json()) == 8
    assert len(many_statements) == len(one_statements), (
        f"discovery-plan queries grew from {len(one_statements)} (1 integration) to {len(many_statements)} "
        "(8 integrations sharing one device profile)"
    )
    record_property("plan_queries_1_vs_8", f"{len(one_statements)} vs {len(many_statements)}")
    assert {json.dumps(item["plan"], sort_keys=True) for item in many.json()} == {
        json.dumps(one.json()[0]["plan"], sort_keys=True)
    }


async def test_discovery_plan_response_is_identical_to_per_integration_resolution(client, auth_headers, db_session):
    headers = await auth_headers("Administrator")
    vendor = await create_vendor(client, headers)
    first_device = await create_device(client, headers, vendor["id"])
    second_device = await create_device(client, headers, vendor["id"])
    collector, _first = await collector_with_integration(
        client, headers, integration_type="snmp", device_profile_id=first_device["id"],
    )
    await _assign_more(client, headers, collector, 3, first_device["id"])
    await _assign_more(client, headers, collector, 2, second_device["id"])
    await _assign_more(client, headers, collector, 1)  # no profile -> null plan

    response = await signed_get(client, collector, "discovery-plan")
    assert response.status_code == 200, response.text
    body = response.json()
    assert len(body) == 7
    assert sorted(item["plan"]["device_profile"]["id"] if item["plan"] else "" for item in body) == sorted(
        [first_device["id"]] * 4 + [second_device["id"]] * 2 + [""]
    )
    assert body == await _expected_plan(db_session, collector["id"])
