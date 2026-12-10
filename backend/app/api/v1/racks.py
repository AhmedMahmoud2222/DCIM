"""Rack endpoints (docs/history/ARCHITECTURE_REVIEW.md §4b/§7c/§8). Create/update/list/retrieve the
`Rack` ManagedAsset subtype; `move`/`retire` own placement via the locked close-then-open
transaction (app/application/placement_service.py); `elevation` is computed on every
read from EquipmentPlacement, never stored (§12/§7c)."""

import uuid
from datetime import datetime
from io import BytesIO

from fastapi import APIRouter, Depends, File, Header, Query, Request, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_db
from app.api.pagination import Page, Pagination, pagination_params
from app.api.v1.bulk_import import BulkImportJobOut, dispatch_parse_job_or_fail
from app.application.access_control import (
    ensure_rack_access,
    ensure_room_access,
    rack_ids_in_site_query,
    rack_visible_clause,
)
from app.application.audit_service import write_audit_log
from app.application.bulk_import.service import create_job as create_bulk_import_job
from app.application.bulk_import.templates import build_rack_template
from app.application.bulk_import.upload import validate_mode, validate_upload_bytes
from app.application.concurrency import check_version_match, require_if_match
from app.application.idempotency import (
    ClaimRef,
    IdempotencyConflict,
    IdempotencyStillProcessing,
    complete_claim,
    get_or_claim,
    hash_request_body,
    release_claim,
    user_principal,
)
from app.application.outbox_service import write_outbox_event
from app.application.placement_service import (
    PlacementConflict,
    get_current_rack_placement,
    get_current_rack_placements,
    lock_rack_placement_and_recheck_scope,
    move_rack,
    observe_rack_placement,
    retire_rack_placement,
)
from app.application.rbac import require_permission
from app.application.spatial_import.boundary import assert_rack_within_room_boundary
from app.application.spatial_validation import validate_coordinate, validate_rotation_degrees
from app.core.errors import ApiError, ConflictError, ForbiddenError, NotFoundError
from app.domain.catalog.models import RackModelRevision
from app.domain.identity.models import ManagedAsset
from app.domain.physical.models import Rack
from app.infrastructure.storage import get_storage_backend

router = APIRouter(prefix="/racks", tags=["racks"])


def _request_ids(request: Request) -> tuple[str | None, str | None]:
    return getattr(request.state, "request_id", None), getattr(request.state, "correlation_id", None)


class RackIn(BaseModel):
    asset_tag: str = Field(max_length=64)
    model_revision_id: uuid.UUID
    name: str = Field(max_length=128)
    owner: str | None = Field(default=None, max_length=128)
    notes: str | None = Field(default=None, max_length=2000)
    # Optional initial placement, opened in the same request if provided.
    room_id: uuid.UUID | None = None
    x_mm: int | None = None
    y_mm: int | None = None
    rotation_deg: int | None = None
    # Issue #104: explicit, audited override when the footprint leaves the room's approved boundary.
    boundary_exception_reason: str | None = Field(default=None, max_length=500)


class RackUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=128)
    owner: str | None = Field(default=None, max_length=128)
    notes: str | None = Field(default=None, max_length=2000)


class RackPlacementOut(BaseModel):
    room_id: uuid.UUID
    x_mm: int | None
    y_mm: int | None
    rotation_deg: int | None
    effective_from: datetime
    # Issue #104: the optimistic-concurrency token for moves and the linked drawn shape (if any).
    version: int = 1
    spatial_object_id: uuid.UUID | None = None

    model_config = {"from_attributes": True}


class RackOut(BaseModel):
    id: uuid.UUID
    asset_tag: str
    lifecycle_status: str
    model_revision_id: uuid.UUID
    name: str
    owner: str | None
    notes: str | None
    version: int
    created_at: datetime
    placement: RackPlacementOut | None = None


class RackMoveIn(BaseModel):
    room_id: uuid.UUID
    x_mm: int | None = None
    y_mm: int | None = None
    rotation_deg: int | None = None
    boundary_exception_reason: str | None = Field(default=None, max_length=500)


async def _serialize_rack(
    db: AsyncSession, rack: Rack, asset: ManagedAsset, *, placements: dict | None = None,
) -> RackOut:
    """`placements` is a page's preloaded current placements keyed by rack id (see `list_racks`); a rack absent from it
    has no current placement. Without it, the single rack's placement is read here."""
    if placements is None:
        placement = await get_current_rack_placement(db, rack.id)
    else:
        placement = placements.get(rack.id)
    return RackOut(
        id=rack.id,
        asset_tag=asset.asset_tag,
        lifecycle_status=asset.lifecycle_status,
        model_revision_id=rack.model_revision_id,
        name=rack.name,
        owner=rack.owner,
        notes=rack.notes,
        version=rack.version,
        created_at=rack.created_at,
        placement=RackPlacementOut.model_validate(placement) if placement is not None else None,
    )


@router.post("", response_model=RackOut, status_code=201)
async def create_rack(
    body: RackIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    ctx=Depends(require_permission("rack:manage")),
) -> RackOut:
    validate_coordinate("x_mm", body.x_mm)
    validate_coordinate("y_mm", body.y_mm)
    validate_rotation_degrees(body.rotation_deg)
    create_boundary_exception = await assert_rack_within_room_boundary(
        db, model_revision_id=body.model_revision_id, room_id=body.room_id, x_mm=body.x_mm, y_mm=body.y_mm,
        rotation_deg=body.rotation_deg, label=body.name, exception_reason=body.boundary_exception_reason,
    )
    if not ctx.scope.unrestricted:
        # A site-restricted user may only create racks directly inside a site they can access;
        # an unplaced rack belongs to no site and would be unreachable for them.
        if body.room_id is None:
            raise ForbiddenError("Site-restricted users must place a new rack in a room of an accessible site.")
        await ensure_room_access(db, ctx.scope, body.room_id)

    request_hash = hash_request_body(body.model_dump(mode="json"))
    claim = None
    if idempotency_key is not None:
        try:
            outcome = await get_or_claim(
                db, principal=user_principal(ctx.user.id), key=idempotency_key,
                endpoint="POST:/racks", request_hash=request_hash,
            )
        except IdempotencyConflict as exc:
            raise ApiError(
                status_code=422, title="Idempotency Key Reused",
                detail="This Idempotency-Key was already used with a different request body.",
            ) from exc
        except IdempotencyStillProcessing as exc:
            raise ApiError(
                status_code=503, title="Request Still Processing",
                detail="An identical request with this Idempotency-Key is still being processed. Retry shortly.",
            ) from exc
        if outcome.cached is not None:
            assert outcome.cached.response_body is not None
            return RackOut(**outcome.cached.response_body)
        claim = outcome.claim
    claim_ref = ClaimRef.of(claim) if claim is not None else None

    try:
        if await db.get(RackModelRevision, body.model_revision_id) is None:
            raise NotFoundError(f"RackModelRevision {body.model_revision_id} not found.")

        asset = ManagedAsset(asset_type="rack", asset_tag=body.asset_tag, lifecycle_status="planned")
        db.add(asset)
        await db.flush()
        rack = Rack(
            id=asset.id, model_revision_id=body.model_revision_id, name=body.name, owner=body.owner, notes=body.notes,
        )
        db.add(rack)
        await db.flush()

        request_id, correlation_id = _request_ids(request)
        await write_audit_log(
            db, actor_user_id=ctx.user.id, action="rack.create", entity_type="rack", entity_id=rack.id,
            request_id=request_id, correlation_id=correlation_id,
            after={"asset_tag": asset.asset_tag, "name": rack.name, "boundary_exception": create_boundary_exception},
        )
        await write_outbox_event(
            db, event_type="RackCreated", aggregate_type="rack", aggregate_id=rack.id,
            payload={"asset_tag": asset.asset_tag, "name": rack.name}, correlation_id=correlation_id,
        )

        if body.room_id is not None:
            await move_rack(
                db,
                rack_id=rack.id,
                room_id=body.room_id,
                x_mm=body.x_mm,
                y_mm=body.y_mm,
                rotation_deg=body.rotation_deg,
            )
            await write_outbox_event(
                db, event_type="RackMoved", aggregate_type="rack", aggregate_id=rack.id,
                payload={"room_id": str(body.room_id)}, correlation_id=correlation_id,
            )

        out = await _serialize_rack(db, rack, asset)
        if claim is not None:
            await complete_claim(db, claim, response_status=201, response_body=out.model_dump(mode="json"))
        await db.commit()
        return out
    except Exception:
        await db.rollback()
        if claim_ref is not None:
            await release_claim(db, claim_ref)
        raise


@router.get("", response_model=Page[RackOut])
async def list_racks(
    site_id: uuid.UUID | None = None,
    db: AsyncSession = Depends(get_db),
    pagination: Pagination = Depends(pagination_params),
    ctx=Depends(require_permission("rack:read")),
) -> Page:
    visible = rack_visible_clause(ctx.scope, Rack.id)
    if site_id is not None:
        visible = and_(visible, Rack.id.in_(rack_ids_in_site_query(site_id)))
    total = (await db.execute(select(func.count()).select_from(Rack).where(visible))).scalar_one()
    rows = (
        await db.execute(
            select(Rack, ManagedAsset)
            .join(ManagedAsset, ManagedAsset.id == Rack.id)
            .where(visible)
            .order_by(Rack.name)
            .offset(pagination.offset)
            .limit(pagination.limit)
        )
    ).all()
    placements = await get_current_rack_placements(db, [rack.id for rack, _ in rows])
    items = [await _serialize_rack(db, rack, asset, placements=placements) for rack, asset in rows]
    return Page(items=items, total=total, limit=pagination.limit, offset=pagination.offset)


# --------------------------------------------------------------------- Bulk import
# Registered before the "/{rack_id}" routes below: Starlette matches path routes in
# registration order, and "/{rack_id}" would otherwise swallow "/import-template" and
# "/import-jobs" as if rack_id=="import-template"/"import-jobs".


@router.get("/import-template")
async def download_rack_import_template(ctx=Depends(require_permission("rack:read"))) -> StreamingResponse:
    content = build_rack_template()
    return StreamingResponse(
        BytesIO(content), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="rack-import-template.xlsx"'},
    )


@router.post("/import-jobs", response_model=BulkImportJobOut, status_code=202)
async def upload_rack_import_job(
    request: Request,
    mode: str = Query(...),
    db: AsyncSession = Depends(get_db),
    file: UploadFile = File(...),
    ctx=Depends(require_permission("rack:import")),
) -> BulkImportJobOut:
    """Untrusted input — same discipline as `upload_floor_plan_file`
    (app/api/v1/floor_plans.py): content-sniffed (real XLSX zip magic bytes, never
    trusted by extension/declared content-type), size-capped, and dispatched to a Celery
    task rather than parsed inline (202 + a job resource the caller polls)."""
    validate_mode(mode)
    content = await file.read()
    file_hash = validate_upload_bytes(content)

    storage = get_storage_backend()
    storage_key = f"{file_hash}.xlsx"
    storage.save(storage_key, content)

    job = await create_bulk_import_job(
        db, import_type="rack", mode=mode, uploaded_by_user_id=ctx.user.id,
        original_filename=(file.filename or "upload.xlsx")[:255], file_hash=file_hash, file_size_bytes=len(content),
        storage_key=storage_key,
    )

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="rack.bulk_import.upload", entity_type="bulk_import_job", entity_id=job.id,
        request_id=request_id, correlation_id=correlation_id,
        after={"filename": job.original_filename, "file_hash": file_hash, "size_bytes": len(content), "mode": mode},
    )
    await db.commit()
    await db.refresh(job)

    await dispatch_parse_job_or_fail(db, job)

    return BulkImportJobOut.from_job(job)


@router.get("/{rack_id}", response_model=RackOut)
async def get_rack(
    rack_id: uuid.UUID, db: AsyncSession = Depends(get_db), ctx=Depends(require_permission("rack:read"))
) -> RackOut:
    await ensure_rack_access(db, ctx.scope, rack_id)
    rack = await db.get(Rack, rack_id)
    if rack is None:
        raise NotFoundError(f"Rack {rack_id} not found.")
    asset = await db.get(ManagedAsset, rack_id)
    assert asset is not None
    return await _serialize_rack(db, rack, asset)


@router.patch("/{rack_id}", response_model=RackOut)
async def update_rack(
    rack_id: uuid.UUID,
    body: RackUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    if_match_version: int = Depends(require_if_match),
    ctx=Depends(require_permission("rack:manage")),
) -> RackOut:
    await ensure_rack_access(db, ctx.scope, rack_id)
    # DB-26 (#360): row lock first (the order bulk import already uses), then the placement locks and a scope
    # re-check, and only then the version compare, so a rack moved out of scope in the meantime is a 404 and
    # never discloses its version. Same primitive as lock_versioned_row, split around the re-check.
    rack = await db.get(Rack, rack_id, with_for_update=True, populate_existing=True)
    if rack is None:
        raise NotFoundError(f"Rack {rack_id} not found.")
    await lock_rack_placement_and_recheck_scope(db, ctx.scope, rack_id)
    check_version_match(expected=if_match_version, actual=rack.version)

    before = {"name": rack.name, "owner": rack.owner, "notes": rack.notes, "version": rack.version}
    if body.name is not None:
        rack.name = body.name
    if body.owner is not None:
        rack.owner = body.owner
    if body.notes is not None:
        rack.notes = body.notes
    rack.version += 1
    await db.flush()

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="rack.update", entity_type="rack", entity_id=rack.id,
        request_id=request_id, correlation_id=correlation_id, before=before,
        after={"name": rack.name, "owner": rack.owner, "notes": rack.notes, "version": rack.version},
    )
    await write_outbox_event(
        db, event_type="RackUpdated", aggregate_type="rack", aggregate_id=rack.id,
        payload={"version": rack.version}, correlation_id=correlation_id,
    )
    await db.commit()
    asset = await db.get(ManagedAsset, rack_id)
    assert asset is not None
    return await _serialize_rack(db, rack, asset)


@router.post("/{rack_id}/move", response_model=RackOut)
async def move_rack_endpoint(
    rack_id: uuid.UUID,
    body: RackMoveIn,
    request: Request,
    db: AsyncSession = Depends(get_db),
    if_match: str | None = Header(default=None, alias="If-Match"),
    ctx=Depends(require_permission("rack:place")),
) -> RackOut:
    validate_coordinate("x_mm", body.x_mm)
    validate_coordinate("y_mm", body.y_mm)
    validate_rotation_degrees(body.rotation_deg)

    await ensure_rack_access(db, ctx.scope, rack_id)
    # DB-26 (#360): observe BEFORE waiting for the placement locks, so a move that commits while we wait still
    # surfaces as the established 409 (move_rack compares against this observation), not a silent overwrite.
    observed = await observe_rack_placement(db, rack_id)
    await lock_rack_placement_and_recheck_scope(db, ctx.scope, rack_id)
    await ensure_room_access(db, ctx.scope, body.room_id)
    rack = await db.get(Rack, rack_id)
    if rack is None:
        raise NotFoundError(f"Rack {rack_id} not found.")
    move_boundary_exception = await assert_rack_within_room_boundary(
        db, model_revision_id=rack.model_revision_id, room_id=body.room_id, x_mm=body.x_mm, y_mm=body.y_mm,
        rotation_deg=body.rotation_deg, label=rack.name, exception_reason=body.boundary_exception_reason,
    )

    if_match_version = int(if_match.strip().strip('"')) if if_match else None
    try:
        await move_rack(
            db, rack_id=rack_id, room_id=body.room_id, x_mm=body.x_mm, y_mm=body.y_mm, rotation_deg=body.rotation_deg,
            if_match_version=if_match_version, observed=observed,
        )
    except PlacementConflict as exc:
        # Read the conflicting row's fields *before* rolling back — Session.rollback()
        # expires every object attached to the session, and an expired attribute access
        # would otherwise attempt an implicit lazy-load reconnect outside of any awaited
        # context (MissingGreenlet), crashing the very handler meant to report the 409.
        current = exc.current
        current_room_id = current.room_id if current is not None else None
        current_version = current.version if current is not None else None
        await db.rollback()
        detail = (
            f"Rack placement was changed by another request; current room_id={current_room_id}, version={current_version}."
            if current is not None
            else "Rack placement was changed by another request and is no longer where expected."
        )
        raise ConflictError(detail=detail) from exc

    request_id, correlation_id = _request_ids(request)
    await write_audit_log(
        db, actor_user_id=ctx.user.id, action="rack.move", entity_type="rack", entity_id=rack_id,
        request_id=request_id, correlation_id=correlation_id,
        after={"room_id": str(body.room_id), "boundary_exception": move_boundary_exception},
    )
    await write_outbox_event(
        db, event_type="RackMoved", aggregate_type="rack", aggregate_id=rack_id,
        payload={"room_id": str(body.room_id)}, correlation_id=correlation_id,
    )
    await db.commit()
    asset = await db.get(ManagedAsset, rack_id)
    assert asset is not None
    return await _serialize_rack(db, rack, asset)


@router.post("/{rack_id}/retire", response_model=RackOut)
async def retire_rack_endpoint(
    rack_id: uuid.UUID,
    request: Request,
    db: AsyncSession = Depends(get_db),
    ctx=Depends(require_permission("rack:place")),
) -> RackOut:
    await ensure_rack_access(db, ctx.scope, rack_id)
    await lock_rack_placement_and_recheck_scope(db, ctx.scope, rack_id)  # DB-26 (#360)
    rack = await db.get(Rack, rack_id)
    if rack is None:
        raise NotFoundError(f"Rack {rack_id} not found.")

    retired = await retire_rack_placement(db, rack_id=rack_id)
    if retired is not None:
        request_id, correlation_id = _request_ids(request)
        await write_audit_log(
            db, actor_user_id=ctx.user.id, action="rack.unplace", entity_type="rack", entity_id=rack_id,
            request_id=request_id, correlation_id=correlation_id, before={"room_id": str(retired.room_id)},
        )
        await write_outbox_event(
            db, event_type="RackUnplaced", aggregate_type="rack", aggregate_id=rack_id, payload={},
            correlation_id=correlation_id,
        )
    await db.commit()
    asset = await db.get(ManagedAsset, rack_id)
    assert asset is not None
    return await _serialize_rack(db, rack, asset)


# --------------------------------------------------------------------- Elevation


class ElevationSlotOut(BaseModel):
    equipment_id: uuid.UUID
    asset_tag: str
    hostname: str | None
    u_start: int
    u_end: int
    side: str
    mounting_method: str | None
    # Phase 10B: NULL for equipment created through the legacy POST /equipment path
    # (never instantiated from a published catalog revision) — the frontend falls back
    # to the plain colored-box rendering (RackElevationView.tsx) whenever this is NULL,
    # exactly as it always has.
    catalog_model_revision_id: uuid.UUID | None


class RackElevationOut(BaseModel):
    rack_id: uuid.UUID
    rack_name: str
    height_u: int
    slots: list[ElevationSlotOut]


@router.get("/{rack_id}/elevation", response_model=RackElevationOut)
async def get_rack_elevation(
    rack_id: uuid.UUID, db: AsyncSession = Depends(get_db), ctx=Depends(require_permission("rack:read"))
) -> RackElevationOut:
    """Computed on every read from EquipmentPlacement — never stored (§12/§7c's closing
    line: "Rack elevation is still computed, never stored")."""
    from app.domain.physical.models import Equipment
    from app.domain.placement.models import EquipmentPlacement

    await ensure_rack_access(db, ctx.scope, rack_id)
    rack = await db.get(Rack, rack_id)
    if rack is None:
        raise NotFoundError(f"Rack {rack_id} not found.")
    model_revision = await db.get(RackModelRevision, rack.model_revision_id)
    assert model_revision is not None

    stmt = (
        select(EquipmentPlacement, ManagedAsset, Equipment)
        .join(ManagedAsset, ManagedAsset.id == EquipmentPlacement.equipment_id)
        .join(Equipment, Equipment.id == EquipmentPlacement.equipment_id)
        .where(
            EquipmentPlacement.rack_id == rack_id,
            EquipmentPlacement.placement_type == "rack_mounted",
            EquipmentPlacement.effective_to.is_(None),
        )
    )
    rows = (await db.execute(stmt)).all()

    # PDU placements share `equipment_placement` (equipment_id -> managed_asset.id), so a
    # rack-mounted PDU appears in the same elevation as equipment, keyed by its asset id.
    pdu_stmt = (
        select(EquipmentPlacement, ManagedAsset)
        .join(ManagedAsset, ManagedAsset.id == EquipmentPlacement.equipment_id)
        .where(
            EquipmentPlacement.rack_id == rack_id,
            EquipmentPlacement.placement_type == "rack_mounted",
            EquipmentPlacement.effective_to.is_(None),
            ManagedAsset.asset_type == "pdu",
        )
    )
    pdu_rows = (await db.execute(pdu_stmt)).all()

    slots = []
    for placement, asset, equipment in rows:
        u_range = placement.u_range
        # Guaranteed by rack_mounted_requires_rack_u_range_and_side (models.py) -- this
        # query already filters placement_type == "rack_mounted", so both are non-NULL
        # here even though the column itself is nullable for other placement types, and
        # placement_service.py always constructs this range with both bounds set (never
        # unbounded), even though Range.lower/.upper are typed Optional in general.
        assert u_range is not None and u_range.lower is not None and u_range.upper is not None
        assert placement.side is not None
        slots.append(
            ElevationSlotOut(
                equipment_id=equipment.id,
                asset_tag=asset.asset_tag,
                hostname=equipment.hostname,
                u_start=u_range.lower,
                u_end=u_range.upper,
                side=placement.side,
                mounting_method=placement.mounting_method,
                catalog_model_revision_id=equipment.catalog_model_revision_id,
            )
        )
    for placement, asset in pdu_rows:
        u_range = placement.u_range
        assert u_range is not None and u_range.lower is not None and u_range.upper is not None
        assert placement.side is not None
        slots.append(
            ElevationSlotOut(
                equipment_id=asset.id,
                asset_tag=asset.asset_tag,
                hostname=None,
                u_start=u_range.lower,
                u_end=u_range.upper,
                side=placement.side,
                mounting_method=placement.mounting_method,
                catalog_model_revision_id=None,
            )
        )
    slots.sort(key=lambda s: s.u_start)
    return RackElevationOut(rack_id=rack.id, rack_name=rack.name, height_u=model_revision.height_u, slots=slots)
