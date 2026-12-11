"""Rack and equipment list pages load current placements in one query per page, and the dashboard summary counts
racks/equipment in SQL instead of pulling their IDs into Python. Responses stay identical to the single-item path."""

import uuid

from sqlalchemy import event

from tests.api._phase2_helpers import create_equipment, create_rack_model_revision
from tests.api.test_user_groups import _make_site


async def _count_queries(db_engine, coro):
    statements: list[str] = []

    def record(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(db_engine.sync_engine, "before_cursor_execute", record)
    try:
        resp = await coro
    finally:
        event.remove(db_engine.sync_engine, "before_cursor_execute", record)
    assert resp.status_code == 200, resp.text
    return len(statements), resp.json()


async def _rack(client, admin, auth_headers, name, room_id=None):
    revision = await create_rack_model_revision(client, auth_headers)
    body = {"asset_tag": f"RK-{uuid.uuid4().hex[:8]}", "model_revision_id": revision, "name": name}
    if room_id is not None:
        body["room_id"] = room_id
    resp = await client.post("/api/v1/racks", json=body, headers=admin)
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _move(client, admin, equipment_id, body):
    resp = await client.post(f"/api/v1/equipment/{equipment_id}/move", json=body, headers=admin)
    assert resp.status_code == 200, resp.text


async def _room(client, admin, floor_id):
    resp = await client.post(
        "/api/v1/rooms", json={"floor_id": floor_id, "code": f"R-{uuid.uuid4().hex[:5]}", "name": "Room 2"}, headers=admin
    )
    assert resp.status_code == 201, resp.text
    return resp.json()["id"]


async def test_rack_list_placement_queries_do_not_scale_with_page_size(client, auth_headers, db_engine):
    admin = await auth_headers("Administrator")
    world = await _make_site(client, admin)
    for i in range(8):
        await _rack(client, admin, auth_headers, f"R-{i:02d}", room_id=world["room"])
    for i in range(2):
        await _rack(client, admin, auth_headers, f"U-{i:02d}")  # unplaced: no current placement row

    small, small_page = await _count_queries(db_engine, client.get("/api/v1/racks?limit=2", headers=admin))
    large, large_page = await _count_queries(db_engine, client.get("/api/v1/racks?limit=10", headers=admin))
    assert len(small_page["items"]) == 2 and len(large_page["items"]) == 10
    assert large == small, f"{small} queries for 2 racks but {large} for 10"

    # Byte-for-byte the same item JSON as the unchanged single-rack endpoint, placed and unplaced alike.
    for item in large_page["items"]:
        single = await client.get(f"/api/v1/racks/{item['id']}", headers=admin)
        assert single.json() == item
    assert [item["placement"] is not None for item in large_page["items"]] == [True] * 8 + [False] * 2
    assert large_page["items"][:2] == small_page["items"]


async def test_equipment_list_placement_queries_do_not_scale_with_page_size(client, auth_headers, db_engine):
    admin = await auth_headers("Administrator")
    world = await _make_site(client, admin)
    rack = await _rack(client, admin, auth_headers, "EQ-RACK", room_id=world["room"])
    # Newest first on the page, so even the 2-item page carries rack-mounted items and runs every per-page lookup.
    for _ in range(3):
        await create_equipment(client, admin, auth_headers)  # unplaced
    for _ in range(3):
        eq = await create_equipment(client, admin, auth_headers)
        await _move(client, admin, eq["id"], {"placement_type": "floor_standing", "room_id": world["room"]})
    for slot in range(4):
        eq = await create_equipment(client, admin, auth_headers)
        await _move(client, admin, eq["id"], {
            "placement_type": "rack_mounted", "room_id": world["room"], "rack_id": rack["id"],
            "u_start": 1 + slot * 2, "u_end": 2 + slot * 2, "side": "front",
        })

    small, small_page = await _count_queries(db_engine, client.get("/api/v1/equipment?limit=2", headers=admin))
    large, large_page = await _count_queries(db_engine, client.get("/api/v1/equipment?limit=10", headers=admin))
    assert len(small_page["items"]) == 2 and len(large_page["items"]) == 10
    assert large == small, f"{small} queries for 2 items but {large} for 10"

    for item in large_page["items"]:
        single = await client.get(f"/api/v1/equipment/{item['id']}", headers=admin)
        assert single.json() == item
    types = sorted(item["placement"]["placement_type"] if item["placement"] else "" for item in large_page["items"])
    assert types == [""] * 3 + ["floor_standing"] * 3 + ["rack_mounted"] * 4


async def test_dashboard_rack_and_equipment_counts_with_and_without_location_filter(client, auth_headers):
    admin = await auth_headers("Administrator")
    world = await _make_site(client, admin)
    room_b = await _room(client, admin, world["floor"])
    empty_room = await _room(client, admin, world["floor"])
    rack_a1 = await _rack(client, admin, auth_headers, "A1", room_id=world["room"])
    await _rack(client, admin, auth_headers, "A2", room_id=world["room"])
    await _rack(client, admin, auth_headers, "B1", room_id=room_b)
    await _rack(client, admin, auth_headers, "UNPLACED")
    for slot in range(2):  # two items in one rack: that rack counts once as occupied
        eq = await create_equipment(client, admin, auth_headers)
        await _move(client, admin, eq["id"], {
            "placement_type": "rack_mounted", "room_id": world["room"], "rack_id": rack_a1["id"],
            "u_start": 1 + slot * 2, "u_end": 2 + slot * 2, "side": "front",
        })
    eq = await create_equipment(client, admin, auth_headers)
    await _move(client, admin, eq["id"], {"placement_type": "floor_standing", "room_id": room_b})
    moved_twice = await create_equipment(client, admin, auth_headers)
    await _move(client, admin, moved_twice["id"], {"placement_type": "floor_standing", "room_id": empty_room})
    again = await client.post(  # history row left behind in empty_room: only the current placement in room_b counts
        f"/api/v1/equipment/{moved_twice['id']}/move", json={"placement_type": "floor_standing", "room_id": room_b},
        headers={**admin, "If-Match": "1"},
    )
    assert again.status_code == 200, again.text
    await create_equipment(client, admin, auth_headers)  # unplaced

    async def counts(query=""):
        body = (await client.get(f"/api/v1/dashboard/summary{query}", headers=admin)).json()
        site, rack = body["site_summary"], body["rack_summary"]
        return site["racks"], site["equipment"], rack["total_racks"], rack["occupied_racks"], rack["available_racks"]

    # (racks, equipment, total_racks, occupied_racks, available_racks): the values the pre-change code returned.
    assert await counts() == (4, 5, 4, 1, 3)
    assert await counts(f"?site_id={world['site']}") == (3, 4, 3, 1, 2)
    assert await counts(f"?room_id={world['room']}") == (2, 2, 2, 1, 1)
    assert await counts(f"?room_id={room_b}") == (1, 2, 1, 0, 1)
    assert await counts(f"?room_id={empty_room}") == (0, 0, 0, 0, 0)
    assert await counts(f"?room_id={uuid.uuid4()}") == (0, 0, 0, 0, 0)  # filter resolving to no rooms
