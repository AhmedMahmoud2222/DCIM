"""Isolated ASGI tests verifying deterministic PostgreSQL ORDER BY pagination on catalog list routes."""

import re
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.dialects import postgresql
from sqlalchemy.sql import Select, operators
from sqlalchemy.sql.elements import BinaryExpression

from app.api.deps import get_db
from app.api.v1.catalog import router
from app.application.rbac import get_auth_context
from app.core.errors import register_exception_handlers
from app.domain.catalog.models import (
    EquipmentModel,
    EquipmentModelRevision,
    RackModel,
    RackModelRevision,
)

PG_DIALECT = postgresql.dialect()
_ORDER_LIMIT_OFFSET_RE = re.compile(r"ORDER BY (.+) LIMIT %\((\w+)\)s(?:::INTEGER)? OFFSET %\((\w+)\)s(?:::INTEGER)?$")

MODEL_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
OTHER_MODEL_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
T0 = datetime(2026, 9, 1, 12, 0, 0, tzinfo=UTC)
T1 = datetime(2026, 9, 2, 12, 0, 0, tzinfo=UTC)


def _uid(n: int) -> uuid.UUID:
    return uuid.UUID(int=n)


def _normalize_sql(compiled: Any) -> str:
    return " ".join(str(compiled).split())


def _order_by_keys(stmt: Select[Any]) -> tuple[str, ...]:
    keys: list[str] = []
    for clause in stmt._order_by_clauses:
        key = getattr(clause, "key", None)
        if not isinstance(key, str):
            raise AssertionError(f"Unsupported ORDER BY clause element: {clause!r}")
        keys.append(key)
    return tuple(keys)


def _apply_eq_filters(rows: list[Any], stmt: Select[Any]) -> list[Any]:
    filtered = list(rows)
    for criterion in stmt._where_criteria:
        if not isinstance(criterion, BinaryExpression) or criterion.operator is not operators.eq:
            raise AssertionError(f"Unsupported WHERE criterion: {criterion!r}")
        col_key = getattr(criterion.left, "key", None)
        target_val = getattr(criterion.right, "value", None)
        if not isinstance(col_key, str):
            raise AssertionError(f"Unsupported WHERE left operand: {criterion.left!r}")
        filtered = [row for row in filtered if getattr(row, col_key) == target_val]
    return filtered


async def _request(
    path: str,
    *,
    rows: list[Any] | None = None,
    permissions: frozenset[str] = frozenset({"rack:read", "equipment:read"}),
    params: dict[str, int] | None = None,
) -> tuple[Any, AsyncMock, list[Select[Any]]]:
    app = FastAPI()
    app.include_router(router)
    register_exception_handlers(app)

    ctx = SimpleNamespace(
        user=SimpleNamespace(id=uuid.uuid4()),
        has_permission=lambda code: code in permissions,
    )
    ctx.for_permission = lambda code: ctx

    captured: list[Select[Any]] = []
    source_rows = list(rows or [])

    def _execute(stmt: Select[Any]) -> MagicMock:
        captured.append(stmt)
        compiled = stmt.compile(dialect=PG_DIALECT)
        sql = _normalize_sql(compiled)
        filtered = _apply_eq_filters(source_rows, stmt)

        result = MagicMock()
        if sql.lower().startswith("select count("):
            result.scalar_one.return_value = len(filtered)
            return result

        match = _ORDER_LIMIT_OFFSET_RE.search(sql)
        assert match is not None, f"Expected ORDER BY ... LIMIT ... OFFSET ..., got: {sql}"
        compiled_params = compiled.params or {}
        limit = int(compiled_params[match.group(2)])
        offset = int(compiled_params[match.group(3)])
        order_keys = _order_by_keys(stmt)
        assert order_keys, f"Expected deterministic ORDER BY columns on: {sql}"

        ordered = sorted(filtered, key=lambda row: tuple(getattr(row, key) for key in order_keys))
        result.scalars.return_value.all.return_value = ordered[offset : offset + limit]
        return result

    db = AsyncMock()
    db.execute = AsyncMock(side_effect=_execute)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_auth_context] = lambda: ctx

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get(path, params=params)
    return response, db, captured


def _build_rack_models() -> tuple[list[RackModel], list[str]]:
    # Four models share manufacturer="Acme" (spanning page boundaries) with scrambled
    # insertion order and non-monotonic UUIDs; "Beta" carries the smallest UUID to
    # ensure manufacturer precedes model_name and id.
    m_acme_a = RackModel(id=_uid(40), manufacturer="Acme", model_name="Model-A", created_at=T0, updated_at=T0)
    m_acme_b = RackModel(id=_uid(20), manufacturer="Acme", model_name="Model-B", created_at=T0, updated_at=T0)
    m_acme_c = RackModel(id=_uid(50), manufacturer="Acme", model_name="Model-C", created_at=T0, updated_at=T0)
    m_acme_d = RackModel(id=_uid(10), manufacturer="Acme", model_name="Model-D", created_at=T0, updated_at=T0)
    m_beta_a = RackModel(id=_uid(1), manufacturer="Beta", model_name="Model-A", created_at=T0, updated_at=T0)
    rows = [m_beta_a, m_acme_d, m_acme_b, m_acme_a, m_acme_c]
    expected_ids = [str(m.id) for m in (m_acme_a, m_acme_b, m_acme_c, m_acme_d, m_beta_a)]
    return rows, expected_ids


def _build_equipment_models() -> tuple[list[EquipmentModel], list[str]]:
    m_acme_a = EquipmentModel(id=_uid(40), manufacturer="Acme", model_name="Switch-A", created_at=T0, updated_at=T0)
    m_acme_b = EquipmentModel(id=_uid(20), manufacturer="Acme", model_name="Switch-B", created_at=T0, updated_at=T0)
    m_acme_c = EquipmentModel(id=_uid(50), manufacturer="Acme", model_name="Switch-C", created_at=T0, updated_at=T0)
    m_acme_d = EquipmentModel(id=_uid(10), manufacturer="Acme", model_name="Switch-D", created_at=T0, updated_at=T0)
    m_beta_a = EquipmentModel(id=_uid(1), manufacturer="Beta", model_name="Switch-A", created_at=T0, updated_at=T0)
    rows = [m_beta_a, m_acme_d, m_acme_b, m_acme_a, m_acme_c]
    expected_ids = [str(m.id) for m in (m_acme_a, m_acme_b, m_acme_c, m_acme_d, m_beta_a)]
    return rows, expected_ids


def _build_rack_revisions() -> tuple[list[RackModelRevision], list[str]]:
    # Four revisions share created_at=T0; T1 revision carries the smallest UUID to
    # confirm created_at sorts before the id tie-breaker. Includes one decoy row for
    # another model to verify WHERE scoping alongside pagination.
    r1 = RackModelRevision(
        id=_uid(10), rack_model_id=MODEL_ID, height_u=42, width_mm=600, depth_mm=1000, weight_capacity_kg=1200,
        created_at=T0, updated_at=T0,
    )
    r2 = RackModelRevision(
        id=_uid(20), rack_model_id=MODEL_ID, height_u=42, width_mm=600, depth_mm=1000, weight_capacity_kg=1250,
        created_at=T0, updated_at=T0,
    )
    r3 = RackModelRevision(
        id=_uid(30), rack_model_id=MODEL_ID, height_u=42, width_mm=600, depth_mm=1000, weight_capacity_kg=1300,
        created_at=T0, updated_at=T0,
    )
    r4 = RackModelRevision(
        id=_uid(40), rack_model_id=MODEL_ID, height_u=42, width_mm=600, depth_mm=1000, weight_capacity_kg=1350,
        created_at=T0, updated_at=T0,
    )
    r_later = RackModelRevision(
        id=_uid(1), rack_model_id=MODEL_ID, height_u=45, width_mm=600, depth_mm=1000, weight_capacity_kg=1400,
        created_at=T1, updated_at=T1,
    )
    decoy = RackModelRevision(
        id=_uid(2), rack_model_id=OTHER_MODEL_ID, height_u=42, width_mm=800, depth_mm=1200, weight_capacity_kg=1500,
        created_at=T0, updated_at=T0,
    )
    rows = [r3, r_later, decoy, r1, r4, r2]
    expected_ids = [str(r.id) for r in (r1, r2, r3, r4, r_later)]
    return rows, expected_ids


def _build_equipment_revisions() -> tuple[list[EquipmentModelRevision], list[str]]:
    r1 = EquipmentModelRevision(
        id=_uid(10), equipment_model_id=MODEL_ID, height_u=2, width_mm=440, depth_mm=700, weight_kg=20,
        created_at=T0, updated_at=T0,
    )
    r2 = EquipmentModelRevision(
        id=_uid(20), equipment_model_id=MODEL_ID, height_u=2, width_mm=440, depth_mm=700, weight_kg=21,
        created_at=T0, updated_at=T0,
    )
    r3 = EquipmentModelRevision(
        id=_uid(30), equipment_model_id=MODEL_ID, height_u=2, width_mm=440, depth_mm=700, weight_kg=22,
        created_at=T0, updated_at=T0,
    )
    r4 = EquipmentModelRevision(
        id=_uid(40), equipment_model_id=MODEL_ID, height_u=2, width_mm=440, depth_mm=700, weight_kg=23,
        created_at=T0, updated_at=T0,
    )
    r_later = EquipmentModelRevision(
        id=_uid(1), equipment_model_id=MODEL_ID, height_u=4, width_mm=440, depth_mm=700, weight_kg=30,
        created_at=T1, updated_at=T1,
    )
    decoy = EquipmentModelRevision(
        id=_uid(2), equipment_model_id=OTHER_MODEL_ID, height_u=1, width_mm=440, depth_mm=500, weight_kg=10,
        created_at=T0, updated_at=T0,
    )
    rows = [r3, r_later, decoy, r1, r4, r2]
    expected_ids = [str(r.id) for r in (r1, r2, r3, r4, r_later)]
    return rows, expected_ids


ENDPOINT_CASES: list[tuple[str, str, str, tuple[str, ...], Callable[[], tuple[list[Any], list[str]]]]] = [
    (
        "/rack-models",
        "rack:read",
        "rack_model.manufacturer, rack_model.model_name, rack_model.id",
        ("manufacturer", "model_name", "id"),
        _build_rack_models,
    ),
    (
        f"/rack-models/{MODEL_ID}/revisions",
        "rack:read",
        "rack_model_revision.created_at, rack_model_revision.id",
        ("created_at", "id"),
        _build_rack_revisions,
    ),
    (
        "/equipment-models",
        "equipment:read",
        "equipment_model.manufacturer, equipment_model.model_name, equipment_model.id",
        ("manufacturer", "model_name", "id"),
        _build_equipment_models,
    ),
    (
        f"/equipment-models/{MODEL_ID}/revisions",
        "equipment:read",
        "equipment_model_revision.created_at, equipment_model_revision.id",
        ("created_at", "id"),
        _build_equipment_revisions,
    ),
]


@pytest.mark.parametrize("path,permission,expected_order_sql,expected_order_keys,_builder", ENDPOINT_CASES)
async def test_catalog_list_compiles_deterministic_postgresql_order_by_limit_offset(
    path: str,
    permission: str,
    expected_order_sql: str,
    expected_order_keys: tuple[str, ...],
    _builder: Callable[[], tuple[list[Any], list[str]]],
) -> None:
    response, db, captured = await _request(
        path,
        permissions=frozenset({permission}),
        params={"limit": 2, "offset": 4},
    )
    assert response.status_code == 200
    assert db.execute.await_count == 2
    assert len(captured) == 2

    count_sql = _normalize_sql(captured[0].compile(dialect=PG_DIALECT))
    assert count_sql.lower().startswith("select count(")

    compiled = captured[1].compile(dialect=PG_DIALECT)
    page_sql = _normalize_sql(compiled)
    match = _ORDER_LIMIT_OFFSET_RE.search(page_sql)
    assert match is not None, page_sql
    assert match.group(1) == expected_order_sql

    compiled_params = compiled.params or {}
    assert compiled_params[match.group(2)] == 2
    assert compiled_params[match.group(3)] == 4
    assert _order_by_keys(captured[1]) == expected_order_keys


@pytest.mark.parametrize("path,permission,_expected_order_sql,_expected_order_keys,builder", ENDPOINT_CASES)
async def test_catalog_list_pages_have_no_duplicates_or_omissions_under_ties(
    path: str,
    permission: str,
    _expected_order_sql: str,
    _expected_order_keys: tuple[str, ...],
    builder: Callable[[], tuple[list[Any], list[str]]],
) -> None:
    rows, expected_ids = builder()
    for dataset in (rows, list(reversed(rows))):
        seen_ids: list[str] = []
        for offset in (0, 2, 4):
            response, _, _ = await _request(
                path,
                rows=dataset,
                permissions=frozenset({permission}),
                params={"limit": 2, "offset": offset},
            )
            assert response.status_code == 200
            payload = response.json()
            assert payload["total"] == len(expected_ids)
            assert payload["limit"] == 2
            assert payload["offset"] == offset
            page_ids = [item["id"] for item in payload["items"]]
            assert page_ids == expected_ids[offset : offset + 2]
            seen_ids.extend(page_ids)

        assert len(seen_ids) == len(set(seen_ids)) == len(expected_ids)
        assert seen_ids == expected_ids


@pytest.mark.parametrize("path,permission", [(case[0], case[1]) for case in ENDPOINT_CASES])
@pytest.mark.parametrize("params", [{"limit": 0}, {"limit": 201}, {"offset": -1}])
async def test_catalog_list_rejects_invalid_pagination_bounds(
    path: str,
    permission: str,
    params: dict[str, int],
) -> None:
    response, db, _ = await _request(path, permissions=frozenset({permission}), params=params)
    assert response.status_code == 422
    db.execute.assert_not_awaited()


@pytest.mark.parametrize(
    "path,wrong_permissions",
    [
        ("/rack-models", frozenset()),
        ("/rack-models", frozenset({"equipment:read"})),
        (f"/rack-models/{MODEL_ID}/revisions", frozenset()),
        (f"/rack-models/{MODEL_ID}/revisions", frozenset({"equipment:read"})),
        ("/equipment-models", frozenset()),
        ("/equipment-models", frozenset({"rack:read"})),
        (f"/equipment-models/{MODEL_ID}/revisions", frozenset()),
        (f"/equipment-models/{MODEL_ID}/revisions", frozenset({"rack:read"})),
    ],
)
async def test_catalog_list_enforces_read_permission(path: str, wrong_permissions: frozenset[str]) -> None:
    response, db, _ = await _request(path, permissions=wrong_permissions)
    assert response.status_code == 403
    db.execute.assert_not_awaited()
