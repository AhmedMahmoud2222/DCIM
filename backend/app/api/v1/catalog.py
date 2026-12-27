"""Rack/Equipment model catalog (docs/history/ARCHITECTURE_REVIEW.md §4b). Create + list only —
a `*ModelRevision` is immutable once created (a corrected spec is a new revision, never
an edit), so there is no update endpoint for a revision; a `*Model`'s manufacturer/name
identity is likewise not editable here (create a new catalog entry instead).

Phase 10A PR-2 (docs/superpowers/specs/2026-09-23-phase-10a-asset-catalog-designer-
design.md §9.1, aligned plan §3.2): the four mutating endpoints below now require
`require_catalog_administrator("catalog:manage")` instead of plain
`require_permission("rack:manage")`/`require_permission("equipment:manage")` — creating a
new catalog model or revision is Administrator-only, by role, not merely by whichever
permission code a deployment happens to grant. The two list (`read`) endpoints per model
keep their existing `rack:read`/`equipment:read` gate unchanged; read access stays broad,
only authoring is tightened.

Phase 10A PR-3 (aligned plan §3.3, product principle 10): the same four endpoints now
also write `write_audit_log`/`write_outbox_event`, synchronously in the same transaction
as their domain mutation, closing the gap noted in spec §1.1 ("No audit or outbox writes
on any existing catalog endpoint... unlike every other domain module"). These four
endpoints are kept, not closed, even though `catalog_designer.py`'s
draft->publish flow is now the complete, structured equivalent: `_phase2_helpers.py` and
every rack/equipment test built on it (dozens of tests across this suite) mint a legacy
model/revision through exactly this path as prerequisite scaffolding, and the frontend
picker built in PR-2 still reads the legacy list endpoints directly — the plan's own
§1.2 item 4 defers repointing that picker at the new `GET /catalog/models` family to
PR-4, not PR-3. Closing these four routes now would break both of those, for no closed
gap (product principle 10 is satisfied by adding audit/outbox, not by removing the
routes) and no scope PR-3 actually claims."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.api.pagination import Page, Pagination, pagination_params
from app.application.audit_service import write_audit_log
from app.application.outbox_service import write_outbox_event
from app.application.rbac import require_catalog_administrator, require_permission
from app.core.errors import NotFoundError
from app.domain.catalog.models import EquipmentModel, EquipmentModelRevision, RackModel, RackModelRevision

router = APIRouter(tags=["catalog"])


def _request_ids(request: Request) -> tuple[str | None, str | None]:
    return getattr(request.state, "request_id", None), getattr(request.state, "correlation_id", None)


# ---------------------------------------------------------------- RackModel
class RackModelIn(BaseModel):
    manufacturer: str
    model_name: str


class RackModelOut(BaseModel):
    id: uuid.UUID
    manufacturer: str
    model_name: str
    created_at: datetime

    model_config = {"from_attributes": True}


class RackModelRevisionIn(BaseModel):
    height_u: int
    width_mm: int
    depth_mm: int
    weight_capacity_kg: int | None = None


class RackModelRevisionOut(BaseModel):
    id: uuid.UUID
    rack_model_id: uuid.UUID
    height_u: int
    width_mm: int
    depth_mm: int
    weight_capacity_kg: int | None
    created_at: datetime

    model_config = {"from_attributes": True}


@router.post("/rack-models", response_model=RackModelOut, status_code=201)
async def create_rack_model(
    body: RackModelIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ctx=Depends(require_catalog_administrator("catalog:manage")),
) -> RackModel:
    model = RackModel(**body.model_dump())
    db.add(model)
    await db.flush()

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="rack_model.create", entity_type="rack_model", entity_id=model.id,
        request_id=request_id, correlation_id=correlation_id,
        after={"manufacturer": model.manufacturer, "model_name": model.model_name},
    )
    await write_outbox_event(
        db, event_type="RackModelCreated", aggregate_type="rack_model", aggregate_id=model.id,
        payload={"manufacturer": model.manufacturer, "model_name": model.model_name}, correlation_id=correlation_id,
    )
    await db.commit()
    await db.refresh(model)
    return model


@router.get("/rack-models", response_model=Page[RackModelOut])
async def list_rack_models(
    db: AsyncSession = Depends(get_db),
    pagination: Pagination = Depends(pagination_params),
    ctx=Depends(require_permission("rack:read")),
) -> Page:
    total = (await db.execute(select(func.count()).select_from(RackModel))).scalar_one()
    rows = (
        await db.execute(
            select(RackModel)
            .order_by(RackModel.manufacturer, RackModel.model_name, RackModel.id)
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).scalars().all()
    return Page(items=list(rows), total=total, limit=pagination.limit, offset=pagination.offset)


@router.post("/rack-models/{rack_model_id}/revisions", response_model=RackModelRevisionOut, status_code=201)
async def create_rack_model_revision(
    rack_model_id: uuid.UUID,
    body: RackModelRevisionIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ctx=Depends(require_catalog_administrator("catalog:manage")),
) -> RackModelRevision:
    if await db.get(RackModel, rack_model_id) is None:
        raise NotFoundError(f"RackModel {rack_model_id} not found.")
    revision = RackModelRevision(rack_model_id=rack_model_id, **body.model_dump())
    db.add(revision)
    await db.flush()

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="rack_model_revision.create", entity_type="rack_model_revision",
        entity_id=revision.id, request_id=request_id, correlation_id=correlation_id,
        after={"rack_model_id": str(rack_model_id), "height_u": revision.height_u},
    )
    await write_outbox_event(
        db, event_type="RackModelRevisionCreated", aggregate_type="rack_model_revision", aggregate_id=revision.id,
        payload={"rack_model_id": str(rack_model_id)}, correlation_id=correlation_id,
    )
    await db.commit()
    await db.refresh(revision)
    return revision


@router.get("/rack-models/{rack_model_id}/revisions", response_model=Page[RackModelRevisionOut])
async def list_rack_model_revisions(
    rack_model_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    pagination: Pagination = Depends(pagination_params),
    ctx=Depends(require_permission("rack:read")),
) -> Page:
    stmt = select(RackModelRevision).where(RackModelRevision.rack_model_id == rack_model_id)
    count_stmt = (
        select(func.count())
        .select_from(RackModelRevision)
        .where(RackModelRevision.rack_model_id == rack_model_id)
    )
    total = (await db.execute(count_stmt)).scalar_one()
    paged_stmt = (
        stmt.order_by(RackModelRevision.created_at, RackModelRevision.id)
        .offset(pagination.offset)
        .limit(pagination.limit)
    )
    rows = (await db.execute(paged_stmt)).scalars().all()
    return Page(items=list(rows), total=total, limit=pagination.limit, offset=pagination.offset)


# ---------------------------------------------------------------- EquipmentModel
class EquipmentModelIn(BaseModel):
    manufacturer: str
    model_name: str


class EquipmentModelOut(BaseModel):
    id: uuid.UUID
    manufacturer: str
    model_name: str
    created_at: datetime

    model_config = {"from_attributes": True}


class EquipmentModelRevisionIn(BaseModel):
    height_u: int | None = None
    width_mm: int | None = None
    depth_mm: int | None = None
    weight_kg: int | None = None


class EquipmentModelRevisionOut(BaseModel):
    id: uuid.UUID
    equipment_model_id: uuid.UUID
    height_u: int | None
    width_mm: int | None
    depth_mm: int | None
    weight_kg: int | None
    created_at: datetime

    model_config = {"from_attributes": True}


@router.post("/equipment-models", response_model=EquipmentModelOut, status_code=201)
async def create_equipment_model(
    body: EquipmentModelIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ctx=Depends(require_catalog_administrator("catalog:manage")),
) -> EquipmentModel:
    model = EquipmentModel(**body.model_dump())
    db.add(model)
    await db.flush()

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="equipment_model.create", entity_type="equipment_model", entity_id=model.id,
        request_id=request_id, correlation_id=correlation_id,
        after={"manufacturer": model.manufacturer, "model_name": model.model_name},
    )
    await write_outbox_event(
        db, event_type="EquipmentModelCreated", aggregate_type="equipment_model", aggregate_id=model.id,
        payload={"manufacturer": model.manufacturer, "model_name": model.model_name}, correlation_id=correlation_id,
    )
    await db.commit()
    await db.refresh(model)
    return model


@router.get("/equipment-models", response_model=Page[EquipmentModelOut])
async def list_equipment_models(
    db: AsyncSession = Depends(get_db),
    pagination: Pagination = Depends(pagination_params),
    ctx=Depends(require_permission("equipment:read")),
) -> Page:
    total = (await db.execute(select(func.count()).select_from(EquipmentModel))).scalar_one()
    rows = (
        await db.execute(
            select(EquipmentModel)
            .order_by(EquipmentModel.manufacturer, EquipmentModel.model_name, EquipmentModel.id)
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).scalars().all()
    return Page(items=list(rows), total=total, limit=pagination.limit, offset=pagination.offset)


@router.post("/equipment-models/{equipment_model_id}/revisions", response_model=EquipmentModelRevisionOut, status_code=201)
async def create_equipment_model_revision(
    equipment_model_id: uuid.UUID,
    body: EquipmentModelRevisionIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ctx=Depends(require_catalog_administrator("catalog:manage")),
) -> EquipmentModelRevision:
    if await db.get(EquipmentModel, equipment_model_id) is None:
        raise NotFoundError(f"EquipmentModel {equipment_model_id} not found.")
    revision = EquipmentModelRevision(equipment_model_id=equipment_model_id, **body.model_dump())
    db.add(revision)
    await db.flush()

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="equipment_model_revision.create", entity_type="equipment_model_revision",
        entity_id=revision.id, request_id=request_id, correlation_id=correlation_id,
        after={"equipment_model_id": str(equipment_model_id)},
    )
    await write_outbox_event(
        db, event_type="EquipmentModelRevisionCreated", aggregate_type="equipment_model_revision",
        aggregate_id=revision.id, payload={"equipment_model_id": str(equipment_model_id)}, correlation_id=correlation_id,
    )
    await db.commit()
    await db.refresh(revision)
    return revision


@router.get("/equipment-models/{equipment_model_id}/revisions", response_model=Page[EquipmentModelRevisionOut])
async def list_equipment_model_revisions(
    equipment_model_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    pagination: Pagination = Depends(pagination_params),
    ctx=Depends(require_permission("equipment:read")),
) -> Page:
    stmt = select(EquipmentModelRevision).where(EquipmentModelRevision.equipment_model_id == equipment_model_id)
    total = (
        await db.execute(
            select(func.count())
            .select_from(EquipmentModelRevision)
            .where(EquipmentModelRevision.equipment_model_id == equipment_model_id)
        )
    ).scalar_one()
    rows = (
        await db.execute(
            stmt.order_by(EquipmentModelRevision.created_at, EquipmentModelRevision.id)
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).scalars().all()
    return Page(items=list(rows), total=total, limit=pagination.limit, offset=pagination.offset)
