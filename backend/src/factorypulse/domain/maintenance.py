"""Maintenance work orders and technicians (doc 02 §2.4, doc 03 matrix).

State machine::

    REQUESTED ─(approval)→ APPROVED → SCHEDULED → IN_PROGRESS → COMPLETED
         └──────────────┴───────────┴────────────┴──→ CANCELLED (managers)

* Maintenance managers (``maintenance_work_order:update`` through a managing role) drive every transition.
* Technicians may only move work orders **assigned to them**, ``SCHEDULED → IN_PROGRESS → COMPLETED``, and record
  the resolution (matrix note 8).
* Users without approval rights request work orders through an approval request (matrix note 7).
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PreconditionFailedError,
    ValidationProblem,
)
from factorypulse.db.models import Machine, Technician, WorkOrder
from factorypulse.domain import audit
from factorypulse.domain.approvals import WorkOrderPayload
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import require, scope_filter
from factorypulse.domain.context import Ctx
from factorypulse.domain.operations import Page, keyset_page, newest_first

WoStatus = Literal["REQUESTED", "APPROVED", "SCHEDULED", "IN_PROGRESS", "COMPLETED", "CANCELLED"]
TERMINAL = ("COMPLETED", "CANCELLED")
TRANSITIONS: dict[str, tuple[str, ...]] = {
    "REQUESTED": ("CANCELLED",),  # REQUESTED → APPROVED only through the approval workflow
    "APPROVED": ("SCHEDULED", "CANCELLED"),
    "SCHEDULED": ("IN_PROGRESS", "CANCELLED"),
    "IN_PROGRESS": ("COMPLETED", "CANCELLED"),
}
TECHNICIAN_TRANSITIONS = {("SCHEDULED", "IN_PROGRESS"), ("IN_PROGRESS", "COMPLETED")}
TECHNICIAN_ROLE = "maintenance_technician"


# ------------------------------------------------------------------ schemas


class WorkOrderOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    wo_number: str
    machine_id: uuid.UUID
    incident_id: uuid.UUID | None
    approval_request_id: uuid.UUID | None
    assigned_technician_id: uuid.UUID | None
    type: str
    priority: str
    status: str
    title: str
    description: str
    due_at: datetime | None
    started_at: datetime | None
    completed_at: datetime | None
    resolution_notes: str | None
    labor_hours: float | None
    created_at: datetime
    updated_at: datetime
    version: int


class WorkOrderDetailOut(WorkOrderOut):
    machine_name: str
    asset_tag: str
    technician_name: str | None
    allowed_transitions: list[str]


class TechnicianOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    user_id: uuid.UUID | None
    factory_id: uuid.UUID
    name: str
    skills: list[str]
    shift: str
    available: bool


class TechnicianUpdate(BaseModel):
    """M8 administration. Changing who a technician is (``user_id``) or their factory is not supported."""

    model_config = ConfigDict(extra="forbid")
    name: str | None = Field(default=None, min_length=1, max_length=200)
    skills: list[str] | None = Field(default=None, max_length=30)
    shift: Literal["DAY", "SWING", "NIGHT"] | None = None
    available: bool | None = None


class WorkOrderCreate(WorkOrderPayload):
    incident_id: uuid.UUID | None = None
    justification: str | None = Field(default=None, max_length=4000)


class TransitionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    to_status: Literal["SCHEDULED", "IN_PROGRESS", "COMPLETED", "CANCELLED"]
    assigned_technician_id: uuid.UUID | None = None
    resolution_notes: str | None = Field(default=None, max_length=4000)
    labor_hours: float | None = Field(default=None, ge=0, le=1000)


# ------------------------------------------------------------------ shared with the action executor


async def next_number(session: AsyncSession, org_id: uuid.UUID, name: str) -> int:
    """Per-tenant counter (row-locked; RLS-protected)."""
    value: int = (
        await session.execute(
            text("""
                INSERT INTO org_counters (organization_id, name, value) VALUES (:org, :name, 1)
                ON CONFLICT (organization_id, name) DO UPDATE SET value = org_counters.value + 1
                RETURNING value
            """),
            {"org": org_id, "name": name},
        )
    ).scalar_one()
    return value


async def insert_work_order(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    machine: Machine,
    payload: WorkOrderPayload,
    status: str,
    incident_id: uuid.UUID | None,
    approval_request_id: uuid.UUID | None,
    actor_id: uuid.UUID | None,
) -> WorkOrder:
    number = await next_number(session, org_id, "work_order")
    wo = WorkOrder(
        organization_id=org_id,
        wo_number=f"WO-{number:06d}",
        machine_id=machine.id,
        incident_id=incident_id,
        approval_request_id=approval_request_id,
        type=payload.type,
        priority=payload.priority,
        status=status,
        title=payload.title,
        description=payload.description,
        due_at=datetime.now(UTC) + timedelta(hours=payload.due_within_hours),
        scope_path=machine.scope_path,
        created_by=actor_id,
        updated_by=actor_id,
    )
    session.add(wo)
    await session.flush()
    return wo


# ------------------------------------------------------------------ read


async def _load(ctx: Ctx, wo_id: uuid.UUID, *, for_update: bool = False) -> WorkOrder:
    stmt = select(WorkOrder).where(WorkOrder.id == wo_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if row is None or not ctx.principal.has("maintenance_work_order:read", row.scope_path):
        raise NotFoundError("Work order not found")
    return row


async def _my_technician_id(ctx: Ctx) -> uuid.UUID | None:
    return (
        await ctx.session.execute(select(Technician.id).where(Technician.user_id == ctx.principal.user_id))
    ).scalar()


def _is_manager(ctx: Ctx, wo: WorkOrder) -> bool:
    roles = ctx.principal.roles_granting("maintenance_work_order:update", wo.scope_path)
    return any(r != TECHNICIAN_ROLE for r in roles)


async def _allowed(ctx: Ctx, wo: WorkOrder) -> list[str]:
    nexts = TRANSITIONS.get(wo.status, ())
    if not ctx.principal.has("maintenance_work_order:update", wo.scope_path):
        return []
    if _is_manager(ctx, wo):
        return list(nexts)
    mine = await _my_technician_id(ctx)
    if mine is None or wo.assigned_technician_id != mine:
        return []
    return [s for s in nexts if (wo.status, s) in TECHNICIAN_TRANSITIONS]


async def get_work_order(ctx: Ctx, wo_id: uuid.UUID) -> WorkOrderDetailOut:
    return await _detail(ctx, await _load(ctx, wo_id))


async def _detail(ctx: Ctx, wo: WorkOrder) -> WorkOrderDetailOut:
    machine = await ctx.session.get(Machine, wo.machine_id)
    tech = await ctx.session.get(Technician, wo.assigned_technician_id) if wo.assigned_technician_id else None
    return WorkOrderDetailOut(
        **WorkOrderOut.model_validate(wo).model_dump(),
        machine_name=machine.name if machine else "",
        asset_tag=machine.asset_tag if machine else "",
        technician_name=tech.name if tech else None,
        allowed_transitions=await _allowed(ctx, wo),
    )


async def list_work_orders(
    ctx: Ctx,
    *,
    status: str | None,
    machine_id: uuid.UUID | None,
    incident_id: uuid.UUID | None,
    open_only: bool,
    assigned_to_me: bool | None,
    cursor: str | None,
    limit: int,
) -> Page[WorkOrder]:
    stmt = select(WorkOrder)
    predicate = scope_filter(WorkOrder.scope_path, ctx.principal.allowed_paths("maintenance_work_order:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if assigned_to_me is None:
        # Technicians default to their own work (doc 05 §2.5).
        assigned_to_me = ctx.principal.role_keys == {TECHNICIAN_ROLE}
    if assigned_to_me:
        mine = await _my_technician_id(ctx)
        if mine is None:
            return Page([], None)
        stmt = stmt.where(WorkOrder.assigned_technician_id == mine)
    if status:
        stmt = stmt.where(WorkOrder.status == status)
    elif open_only:
        stmt = stmt.where(WorkOrder.status.not_in(TERMINAL))
    if machine_id:
        stmt = stmt.where(WorkOrder.machine_id == machine_id)
    if incident_id:
        stmt = stmt.where(WorkOrder.incident_id == incident_id)
    stmt = newest_first(stmt, WorkOrder.created_at, WorkOrder.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda w: (w.created_at, w.id))


async def maintenance_history(ctx: Ctx, machine_id: uuid.UUID, limit: int = 50) -> list[WorkOrder]:
    machine: Machine = await load_asset(ctx, KINDS["machine"], machine_id)
    await require(ctx, "maintenance_work_order:read", machine.scope_path, "machine", machine_id)
    rows = await ctx.session.execute(
        select(WorkOrder)
        .where(WorkOrder.machine_id == machine_id)
        .order_by(WorkOrder.created_at.desc())
        .limit(max(1, min(limit, 200)))
    )
    return list(rows.scalars())


async def list_technicians(ctx: Ctx, factory_id: uuid.UUID | None, available: bool | None) -> list[Technician]:
    stmt = select(Technician)
    predicate = scope_filter(
        Technician.scope_path, ctx.principal.allowed_paths("technician:read"), include_ancestors=True
    )
    if predicate is not None:
        stmt = stmt.where(predicate)
    if factory_id:
        stmt = stmt.where(Technician.factory_id == factory_id)
    if available is not None:
        stmt = stmt.where(Technician.available == available)
    return list((await ctx.session.execute(stmt.order_by(Technician.name).limit(200))).scalars())


async def update_technician(ctx: Ctx, technician_id: uuid.UUID, data: TechnicianUpdate) -> Technician:
    tech = await ctx.session.get(Technician, technician_id)
    if tech is None or not ctx.principal.can_see("technician:read", tech.scope_path):
        raise NotFoundError("Technician not found")
    await require(ctx, "technician:update", tech.scope_path, "technician", tech.id)
    changes = data.model_dump(exclude_unset=True)
    if "skills" in changes and changes["skills"] is not None:
        changes["skills"] = sorted({s.strip().upper() for s in changes["skills"] if s.strip()})
    before = {k: getattr(tech, k) for k in changes}
    for key, value in changes.items():
        if value is not None:
            setattr(tech, key, value)
    await ctx.session.flush()
    await audit.record(ctx, "technician.update", "technician", tech.id, details={"before": before, "after": changes})
    return tech


# ------------------------------------------------------------------ write


async def create_work_order(ctx: Ctx, data: WorkOrderCreate) -> tuple[str, Any]:
    """Managers with approval rights create an APPROVED work order directly. Other requesters get an approval
    request instead. Returns ``("work_order", detail)`` or ``("approval_request", row)``."""
    from factorypulse.domain import approvals

    machine: Machine = await load_asset(ctx, KINDS["machine"], data.machine_id)
    await require(ctx, "maintenance_work_order:create", machine.scope_path, "maintenance_work_order", None)
    payload = WorkOrderPayload.model_validate(data.model_dump(exclude={"incident_id", "justification"}))
    if not ctx.principal.has("maintenance_work_order:approve", machine.scope_path):
        req = await approvals.create_request(
            ctx,
            action_type="MAINTENANCE_WORK_ORDER",
            payload=payload.model_dump(mode="json"),
            justification=data.justification or data.description,
            incident_id=data.incident_id,
        )
        return "approval_request", req
    if data.incident_id is not None:
        from factorypulse.domain.operations import get_incident

        await get_incident(ctx, data.incident_id)  # 404 unless visible
    wo = await insert_work_order(
        ctx.session,
        org_id=ctx.org_id,
        machine=machine,
        payload=payload,
        status="APPROVED",
        incident_id=data.incident_id,
        approval_request_id=None,
        actor_id=ctx.principal.user_id,
    )
    await audit.record(
        ctx, "work_order.create", "maintenance_work_order", wo.id, details={"wo_number": wo.wo_number, "direct": True}
    )
    return "work_order", await _detail(ctx, wo)


async def transition(ctx: Ctx, wo_id: uuid.UUID, data: TransitionIn, if_match: int) -> WorkOrderDetailOut:
    wo = await _load(ctx, wo_id, for_update=True)
    await require(ctx, "maintenance_work_order:update", wo.scope_path, "maintenance_work_order", wo.id)
    if wo.version != if_match:
        raise PreconditionFailedError(f"Current version is {wo.version}")
    target = data.to_status
    if target not in TRANSITIONS.get(wo.status, ()):
        raise ConflictError(f"Cannot move a work order from {wo.status} to {target}")
    if not _is_manager(ctx, wo):
        mine = await _my_technician_id(ctx)
        if mine is None or wo.assigned_technician_id != mine or (wo.status, target) not in TECHNICIAN_TRANSITIONS:
            await audit.record_denial(ctx, "maintenance_work_order:update", "maintenance_work_order", wo.id)
            raise ForbiddenError("Technicians may only progress work orders assigned to them")
    now = datetime.now(UTC)
    details: dict[str, Any] = {"from": wo.status, "to": target}
    if target == "SCHEDULED":
        tech_id = data.assigned_technician_id or wo.assigned_technician_id
        if tech_id is None:
            raise ValidationProblem("Scheduling requires assigned_technician_id")
        tech = await ctx.session.get(Technician, tech_id)
        factory_path = ".".join(str(wo.scope_path).split(".")[:2])
        if tech is None or str(tech.scope_path) != factory_path:
            raise ValidationProblem("The technician must belong to the work order's factory")
        wo.assigned_technician_id = tech.id
        details["assigned_technician_id"] = str(tech.id)
    elif data.assigned_technician_id is not None:
        raise ValidationProblem("Technicians are assigned when scheduling")
    if target == "IN_PROGRESS":
        wo.started_at = now
    if target == "COMPLETED":
        if not data.resolution_notes:
            raise ValidationProblem("Completing a work order requires resolution_notes")
        wo.completed_at = now
        wo.labor_hours = data.labor_hours
    if data.resolution_notes is not None:
        wo.resolution_notes = data.resolution_notes
    wo.status = target
    wo.version += 1
    wo.updated_by = ctx.principal.user_id
    wo.updated_at = now
    await ctx.session.flush()
    await audit.record(ctx, "work_order.transition", "maintenance_work_order", wo.id, details=details)
    return await _detail(ctx, wo)
