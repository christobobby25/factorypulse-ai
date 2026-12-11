"""Quality (doc 05 §2.4): inspections, defects, and the defect Pareto used to correlate defects with machines,
material lots and suppliers.

Inspections are recorded against a production batch (line-scoped). Defects belong to an inspection and may name the
machine and the material lot involved; the lot must be one the batch consumed. Defect and inspection ``notes`` are
free text from people or the MES and are **untrusted** (doc 06 §5): stored as given, never interpreted.

Every recorded inspection publishes a ``business.signal`` so the correlator's quality rule can look for a defect
spike on the line (incidents/business.py).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select, text

from factorypulse.bus.postgres import publish
from factorypulse.core.errors import NotFoundError, ValidationProblem
from factorypulse.db.models import (
    BatchMaterialLot,
    Defect,
    Machine,
    ProductionBatch,
    ProductionLine,
    QualityInspection,
)
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import require, scope_filter
from factorypulse.domain.context import Ctx
from factorypulse.domain.operations import Page, keyset_page, newest_first
from factorypulse.events.models import BusinessSignal, CloudEvent

SOURCE = "/factorypulse/api/quality"
Category = Literal["DIMENSIONAL", "SURFACE", "MATERIAL", "ASSEMBLY", "FUNCTIONAL"]
DefectSeverity = Literal["MINOR", "MAJOR", "CRITICAL"]
MAX_PARETO_RANGE = timedelta(days=92)


# ------------------------------------------------------------------ schemas


class DefectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    defect_code: str = Field(min_length=1, max_length=20, pattern=r"^[A-Z0-9][A-Z0-9_-]*$")
    category: Category
    severity: DefectSeverity
    quantity: int = Field(gt=0, le=1_000_000)
    machine_id: uuid.UUID | None = None
    lot_id: uuid.UUID | None = None
    notes: str | None = Field(default=None, max_length=4000)


class DefectCreate(DefectIn):
    inspection_id: uuid.UUID


class InspectionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    batch_id: uuid.UUID
    inspection_type: Literal["IN_PROCESS", "FINAL", "INCOMING"] = "IN_PROCESS"
    sample_size: int = Field(gt=0, le=1_000_000)
    defective_units: int = Field(ge=0)
    result: Literal["PASS", "FAIL", "CONDITIONAL"]
    inspected_at: datetime | None = None
    notes: str | None = Field(default=None, max_length=4000)
    defects: list[DefectIn] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def _consistent(self) -> InspectionCreate:
        if self.defective_units > self.sample_size:
            raise ValueError("defective_units cannot exceed sample_size")
        if self.inspected_at is not None and self.inspected_at.tzinfo is None:
            raise ValueError("inspected_at must include a time zone")
        return self


class DefectOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    inspection_id: uuid.UUID
    line_id: uuid.UUID
    machine_id: uuid.UUID | None
    lot_id: uuid.UUID | None
    defect_code: str
    category: str
    severity: str
    quantity: int
    notes: str | None = Field(description="Untrusted free text, shown as given")
    detected_at: datetime


class InspectionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    batch_id: uuid.UUID
    line_id: uuid.UUID
    inspector_user_id: uuid.UUID | None
    inspection_type: str
    sample_size: int
    defective_units: int
    defect_rate: float
    result: str
    inspected_at: datetime
    notes: str | None = Field(description="Untrusted free text, shown as given")


class InspectionDetailOut(InspectionOut):
    defects: list[DefectOut]


class ParetoRow(BaseModel):
    key: str
    label: str
    defect_units: int
    defect_records: int
    share: float = Field(description="Share of all defect units in the result")
    cumulative_share: float


def inspection_out(row: QualityInspection) -> InspectionOut:
    return InspectionOut(
        **{k: getattr(row, k) for k in InspectionOut.model_fields if k != "defect_rate"},
        defect_rate=round(row.defective_units / row.sample_size, 4),
    )


# ------------------------------------------------------------------ inspections


async def _batch(ctx: Ctx, batch_id: uuid.UUID, permission: str | None) -> ProductionBatch:
    """``permission=None``: integration feed, bounded by the tenant (RLS) rather than a person's scope."""
    batch = await ctx.session.get(ProductionBatch, batch_id)
    if batch is None or (permission is not None and not ctx.principal.can_see("asset:read", batch.scope_path)):
        raise NotFoundError("Batch not found")
    if permission is not None:
        await require(ctx, permission, batch.scope_path, "quality_inspection", None)
    return batch


async def _validate_defect_refs(ctx: Ctx, batch: ProductionBatch, d: DefectIn) -> None:
    if d.machine_id is not None:
        machine = await ctx.session.get(Machine, d.machine_id)
        if machine is None or machine.line_id != batch.line_id:
            raise ValidationProblem(f"Machine {d.machine_id} is not on the batch's line")
    if d.lot_id is not None:
        consumed = await ctx.session.get(BatchMaterialLot, (ctx.org_id, batch.id, d.lot_id))
        if consumed is None:
            raise ValidationProblem(f"Lot {d.lot_id} was not consumed by batch {batch.batch_number}")


async def record_inspection(ctx: Ctx, data: InspectionCreate, *, feed: bool = False) -> QualityInspection:
    """Record an inspection and its defects. ``feed=True``: from the MES integration, which is authorized by
    ``integration:execute`` instead of a person's quality permissions (and has no inspector)."""
    batch = await _batch(ctx, data.batch_id, None if feed else "quality_inspection:create")
    if data.defects and not feed:
        await require(ctx, "defect:create", batch.scope_path, "defect", None)
    for d in data.defects:
        await _validate_defect_refs(ctx, batch, d)
    inspected_at = data.inspected_at or datetime.now(UTC)
    user = None if feed else ctx.principal.user_id
    row = QualityInspection(
        organization_id=ctx.org_id,
        batch_id=batch.id,
        line_id=batch.line_id,
        inspector_user_id=user,
        inspection_type=data.inspection_type,
        sample_size=data.sample_size,
        defective_units=data.defective_units,
        result=data.result,
        inspected_at=inspected_at,
        notes=data.notes,
        scope_path=batch.scope_path,
        created_by=user,
        updated_by=user,
    )
    ctx.session.add(row)
    await ctx.session.flush()
    for d in data.defects:
        ctx.session.add(_defect_row(ctx, batch, row, d, inspected_at, user))
    await ctx.session.flush()
    await audit.record(
        ctx,
        "quality_inspection.create",
        "quality_inspection",
        row.id,
        details={"batch": batch.batch_number, "result": data.result, "defects": len(data.defects), "feed": feed},
    )
    await _signal(ctx, row)
    return row


def _defect_row(
    ctx: Ctx,
    batch: ProductionBatch,
    inspection: QualityInspection,
    d: DefectIn,
    at: datetime,
    user: uuid.UUID | None,
) -> Defect:
    return Defect(
        organization_id=ctx.org_id,
        inspection_id=inspection.id,
        line_id=batch.line_id,
        machine_id=d.machine_id,
        lot_id=d.lot_id,
        defect_code=d.defect_code,
        category=d.category,
        severity=d.severity,
        quantity=d.quantity,
        notes=d.notes,
        detected_at=at,
        created_by=user,
        scope_path=batch.scope_path,
    )


async def _signal(ctx: Ctx, inspection: QualityInspection) -> None:
    line = await ctx.session.get(ProductionLine, inspection.line_id)
    factory_id = (
        await ctx.session.execute(
            text("SELECT d.factory_id FROM departments d WHERE d.id = :d"), {"d": line.department_id if line else None}
        )
    ).scalar()
    await publish(
        ctx.session,
        "business-events",
        CloudEvent.wrap(
            BusinessSignal(
                kind="QUALITY_INSPECTION",
                entity_id=inspection.id,
                factory_id=factory_id,
                line_id=inspection.line_id,
                occurred_at=inspection.inspected_at,
            ),
            type="com.factorypulse.business.signal.v1",
            source=SOURCE,
            orgid=ctx.org_id,
            factoryid=factory_id,
            subject=f"quality-inspections/{inspection.id}",
        ),
        key=f"line:{inspection.line_id}",
    )


async def list_inspections(
    ctx: Ctx,
    *,
    line_id: uuid.UUID | None,
    batch_id: uuid.UUID | None,
    result: str | None,
    cursor: str | None,
    limit: int,
) -> Page[QualityInspection]:
    stmt = select(QualityInspection)
    predicate = scope_filter(QualityInspection.scope_path, ctx.principal.allowed_paths("quality_inspection:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if line_id:
        stmt = stmt.where(QualityInspection.line_id == line_id)
    if batch_id:
        stmt = stmt.where(QualityInspection.batch_id == batch_id)
    if result:
        stmt = stmt.where(QualityInspection.result == result)
    stmt = newest_first(stmt, QualityInspection.inspected_at, QualityInspection.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.inspected_at, r.id))


async def get_inspection(ctx: Ctx, inspection_id: uuid.UUID) -> InspectionDetailOut:
    row = await ctx.session.get(QualityInspection, inspection_id)
    if row is None or not ctx.principal.has("quality_inspection:read", row.scope_path):
        raise NotFoundError("Inspection not found")
    defects: list[Defect] = []
    if ctx.principal.has("defect:read", row.scope_path):
        defects = list(
            (
                await ctx.session.execute(
                    select(Defect).where(Defect.inspection_id == row.id).order_by(Defect.quantity.desc())
                )
            ).scalars()
        )
    return InspectionDetailOut(
        **inspection_out(row).model_dump(), defects=[DefectOut.model_validate(d) for d in defects]
    )


# ------------------------------------------------------------------ defects


async def create_defect(ctx: Ctx, data: DefectCreate) -> Defect:
    inspection = await ctx.session.get(QualityInspection, data.inspection_id)
    if inspection is None or not ctx.principal.can_see("asset:read", inspection.scope_path):
        raise NotFoundError("Inspection not found")
    await require(ctx, "defect:create", inspection.scope_path, "defect", None)
    batch = await ctx.session.get(ProductionBatch, inspection.batch_id)
    assert batch is not None  # composite FK
    await _validate_defect_refs(ctx, batch, data)
    row = _defect_row(
        ctx,
        batch,
        inspection,
        DefectIn(**data.model_dump(exclude={"inspection_id"})),
        datetime.now(UTC),
        ctx.principal.user_id,
    )
    ctx.session.add(row)
    await ctx.session.flush()
    await audit.record(ctx, "defect.create", "defect", row.id, details={"code": data.defect_code})
    await _signal(ctx, inspection)
    return row


async def get_defect(ctx: Ctx, defect_id: uuid.UUID) -> Defect:
    row = await ctx.session.get(Defect, defect_id)
    if row is None or not ctx.principal.has("defect:read", row.scope_path):
        raise NotFoundError("Defect not found")
    return row


async def list_defects(
    ctx: Ctx,
    *,
    line_id: uuid.UUID | None,
    machine_id: uuid.UUID | None,
    lot_id: uuid.UUID | None,
    category: str | None,
    since: datetime | None,
    cursor: str | None,
    limit: int,
) -> Page[Defect]:
    stmt = select(Defect)
    predicate = scope_filter(Defect.scope_path, ctx.principal.allowed_paths("defect:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    for col, value in ((Defect.line_id, line_id), (Defect.machine_id, machine_id), (Defect.lot_id, lot_id)):
        if value:
            stmt = stmt.where(col == value)
    if category:
        stmt = stmt.where(Defect.category == category)
    if since:
        stmt = stmt.where(Defect.detected_at >= since)
    stmt = newest_first(stmt, Defect.detected_at, Defect.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.detected_at, r.id))


PARETO_GROUPS: dict[str, tuple[str, str, str]] = {
    # group_by -> (key expression, label expression, extra joins)
    "defect_code": ("d.defect_code", "d.defect_code", ""),
    "category": ("d.category", "d.category", ""),
    "machine": (
        "coalesce(d.machine_id::text, 'unattributed')",
        "coalesce(min(m.asset_tag || ' ' || m.name), 'Unattributed')",
        "LEFT JOIN machines m ON m.id = d.machine_id",
    ),
    "lot": (
        "coalesce(d.lot_id::text, 'unattributed')",
        "coalesce(min(ml.lot_number || ' (' || ii.sku || ')'), 'Unattributed')",
        "LEFT JOIN material_lots ml ON ml.id = d.lot_id LEFT JOIN inventory_items ii ON ii.id = ml.inventory_item_id",
    ),
    "supplier": (
        "coalesce(ml.supplier_id::text, 'unattributed')",
        "coalesce(min(s.name), 'Unattributed')",
        "LEFT JOIN material_lots ml ON ml.id = d.lot_id LEFT JOIN suppliers s ON s.id = ml.supplier_id",
    ),
    "line": ("d.line_id::text", "min(pl.code || ' — ' || pl.name)", "JOIN production_lines pl ON pl.id = d.line_id"),
}


async def pareto(
    ctx: Ctx,
    *,
    group_by: str,
    start: datetime | None,
    end: datetime | None,
    line_id: uuid.UUID | None,
    factory_id: uuid.UUID | None,
    limit: int = 20,
) -> list[ParetoRow]:
    """Defect units by code, category, machine, material lot, supplier or line, largest first (Pareto)."""
    if group_by not in PARETO_GROUPS:
        raise ValidationProblem(f"group_by must be one of {sorted(PARETO_GROUPS)}")
    end = end or datetime.now(UTC)
    start = start or end - timedelta(days=14)
    if start >= end or end - start > MAX_PARETO_RANGE:
        raise ValidationProblem("Give a range of at most 92 days with 'from' before 'to'")
    paths = ctx.principal.allowed_paths("defect:read")
    if paths == []:
        return []
    where = ["d.detected_at >= :start", "d.detected_at < :end"]
    params: dict[str, Any] = {"start": start, "end": end}
    if paths is not None:
        where.append("d.scope_path <@ ANY(CAST(:paths AS ltree[]))")
        params["paths"] = list(paths)
    if line_id:
        await load_asset(ctx, KINDS["line"], line_id)  # 404 outside the tenant or the caller's scopes
        where.append("d.line_id = :line")
        params["line"] = line_id
    if factory_id:
        factory = await load_asset(ctx, KINDS["factory"], factory_id)
        where.append("d.scope_path <@ CAST(:fpath AS ltree)")
        params["fpath"] = str(factory.scope_path)
    key, label, joins = PARETO_GROUPS[group_by]
    clause = " AND ".join(where)
    total = int(
        (await ctx.session.execute(text(f"SELECT coalesce(sum(d.quantity), 0) FROM defects d WHERE {clause}"), params))  # noqa: S608
        .scalar_one()
    )
    rows = (
        await ctx.session.execute(
            text(f"""
            SELECT {key} AS key, {label} AS label, sum(d.quantity) AS units, count(*) AS records
            FROM defects d {joins}
            WHERE {clause}
            GROUP BY {key}
            ORDER BY units DESC, key
            LIMIT :limit
            """),  # noqa: S608 - fixed expressions from PARETO_GROUPS; values are bound parameters
            {**params, "limit": max(1, min(limit, 100))},
        )
    ).all()
    total = total or 1
    out, running = [], 0
    for r in rows:
        running += int(r.units)
        out.append(
            ParetoRow(
                key=str(r.key),
                label=str(r.label),
                defect_units=int(r.units),
                defect_records=int(r.records),
                share=round(int(r.units) / total, 4),
                cumulative_share=round(running / total, 4),
            )
        )
    return out
