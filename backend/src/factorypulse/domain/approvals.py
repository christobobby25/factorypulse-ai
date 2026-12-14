"""Approval workflow (doc 03 §5): requests from users or agents, human decisions with separation of duties, and
the hand-off to the action executor.

Every rule here is also enforced in the database (migration 0003): requester ≠ approver and initiator ≠ approver
for high-risk agent proposals (trigger), one vote per approver (unique), only valid state transitions (trigger),
approvals counted before APPROVED (trigger), and agents can never decide (decisions reference ``users``).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import and_, cast, exists, func, or_, select
from sqlalchemy.exc import IntegrityError

from factorypulse.authz.engine import ActorType
from factorypulse.bus.postgres import publish
from factorypulse.core import telemetry
from factorypulse.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    PreconditionFailedError,
    SeparationOfDutiesError,
    ValidationProblem,
)
from factorypulse.db.models import (
    AgentRun,
    ApprovalDecision,
    ApprovalRequest,
    Factory,
    Incident,
    InventoryItem,
    InventoryMovement,
    Ltree,
    Machine,
    MachineAnomaly,
    MachineShutdown,
    Organization,
    ProductionLine,
    ProductionOrder,
    PurchaseOrder,
    RoleAssignment,
    Supplier,
    User,
    WorkOrder,
)
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import require, scope_filter
from factorypulse.domain.context import Ctx
from factorypulse.domain.operations import Page, keyset_page, newest_first
from factorypulse.events.models import ActionExecute, ApprovalDecided, ApprovalRequested, CloudEvent, Severity

SOURCE = "/factorypulse/api/approvals"
OPEN_WO_STATUSES = ("REQUESTED", "APPROVED", "SCHEDULED", "IN_PROGRESS")
SUPPORTING_ANOMALY_WINDOW = timedelta(hours=24)
SENIOR_ROLES = ["plant_manager"]  # matrix notes 6 and 11: "requires Plant Manager approval"
DEFAULT_PURCHASE_LIMITS = {"supply_chain_manager": 25_000.0, "plant_manager": 250_000.0}
DEFAULT_ADJUSTMENT_VALUE_LIMIT = 5_000.0
UNLIMITED_PURCHASE_ROLES = ("org_admin",)
OPEN_ORDER_STATUSES = ("PLANNED", "RELEASED", "IN_PROGRESS", "ON_HOLD")
AGENT_PURCHASE_MAX_DAYS = 90  # doc 06 §5.4: purchase quantity at most 3 months of typical usage


# ------------------------------------------------------------------ payloads


class WorkOrderPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: uuid.UUID
    type: Literal["PREVENTIVE", "CORRECTIVE", "PREDICTIVE", "INSPECTION"] = "CORRECTIVE"
    priority: Literal["P1", "P2", "P3", "P4"]
    title: str = Field(min_length=3, max_length=200)
    description: str = Field(min_length=1, max_length=4000)
    due_within_hours: int = Field(default=48, ge=1, le=720)


class ShutdownPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    machine_id: uuid.UUID
    reason: str = Field(min_length=3, max_length=2000)


class SchedulePayload(BaseModel):
    """Move, re-line or re-prioritise one production order. Duration is kept when the start moves."""

    model_config = ConfigDict(extra="forbid")
    production_order_id: uuid.UUID
    new_planned_start: datetime | None = None
    new_line_id: uuid.UUID | None = None
    new_priority: int | None = Field(default=None, ge=1, le=5)
    reason: str = Field(min_length=3, max_length=2000)

    @model_validator(mode="after")
    def _changes_something(self) -> SchedulePayload:
        if self.new_planned_start is None and self.new_line_id is None and self.new_priority is None:
            raise ValueError("Give at least one of new_planned_start, new_line_id, new_priority")
        if self.new_planned_start is not None and self.new_planned_start.tzinfo is None:
            raise ValueError("new_planned_start must include a time zone")
        return self


class PurchaseLine(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inventory_item_id: uuid.UUID
    quantity: float = Field(gt=0, le=1_000_000)
    unit_price: float | None = Field(default=None, ge=0, le=1_000_000)  # default: the item's standard cost


class PurchasePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    supplier_id: uuid.UUID
    factory_id: uuid.UUID
    lines: list[PurchaseLine] = Field(min_length=1, max_length=50)
    reason: str = Field(min_length=3, max_length=2000)

    @model_validator(mode="after")
    def _distinct_items(self) -> PurchasePayload:
        if len({line.inventory_item_id for line in self.lines}) != len(self.lines):
            raise ValueError("Each inventory item may appear once")
        return self


class AdjustmentPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inventory_item_id: uuid.UUID
    quantity_delta: float = Field(ge=-1_000_000, le=1_000_000)
    reason: str = Field(min_length=3, max_length=2000)

    @model_validator(mode="after")
    def _nonzero(self) -> AdjustmentPayload:
        if self.quantity_delta == 0:
            raise ValueError("quantity_delta must not be zero")
        return self


# ------------------------------------------------------------------ action types


@dataclass(frozen=True)
class Assessment:
    """What a request is about and the rules that apply to it, fixed when it is submitted."""

    target_type: str  # machine | production_order | factory | inventory_item
    target_id: uuid.UUID
    target_path: str  # requester permissions are checked here
    scope_path: str  # approvers need the approve permission here (may be escalated above the target)
    title: str
    risk: Severity
    machine: Machine | None = None
    amount: float | None = None
    required_approvals: int = 1
    policy: dict[str, Any] = field(default_factory=dict)

    @property
    def factory_path(self) -> str:
        return ".".join(self.target_path.split(".")[:2])


@dataclass(frozen=True)
class AgentOrigin:
    """Set when an agent tool submits the request: the run, its initiator, and the evidence it may cite."""

    run_id: uuid.UUID
    initiating_user_id: uuid.UUID | None
    evidence_refs: frozenset[str] = field(default_factory=frozenset)


Assess = Callable[[Ctx, Any], Awaitable[Assessment]]
AgentCheck = Callable[[Ctx, "ActionSpec", Any, Assessment], Awaitable[None]]


@dataclass(frozen=True)
class ActionSpec:
    action_type: str
    payload_model: type[BaseModel]
    request_permission: str  # needed (with approval_request:create) over the target to submit
    approve_permission: str  # needed at decision time, over the request's scope
    expiry: timedelta
    assess: Assess
    agent_check: AgentCheck  # deterministic validators for agent proposals (doc 06 §5.4)
    result_type: str  # resource the executor creates or changes


def _with_tag(title: str, asset_tag: str) -> str:
    return title if asset_tag in title else f"{title} — {asset_tag}"


async def _org_settings(ctx: Ctx) -> dict[str, Any]:
    org = await ctx.session.get(Organization, ctx.org_id)
    return dict(org.settings or {}) if org is not None else {}


def purchase_limit(ctx: Ctx, settings: dict[str, Any], path: str) -> float | None:
    """The caller's purchase approval limit at ``path`` (matrix note 9): the highest limit among the roles through
    which they hold ``purchase_order:approve`` there. ``None`` = no approval rights; ``inf`` = no limit."""
    roles = {r for r in ctx.principal.roles_granting("purchase_order:approve", path) if r}
    if not roles:
        return None
    if roles & set(UNLIMITED_PURCHASE_ROLES):
        return float("inf")
    limits = {**DEFAULT_PURCHASE_LIMITS, **settings.get("purchase_approval_limits", {})}
    return max(float(limits.get(r, 0)) for r in roles)


async def _assess_machine_action(ctx: Ctx, data: Any, risk: Severity, title: str) -> Assessment:
    machine: Machine = await load_asset(ctx, KINDS["machine"], data.machine_id)
    path = str(machine.scope_path)
    return Assessment("machine", machine.id, path, path, title.format(m=machine), risk, machine=machine)


async def _assess_work_order(ctx: Ctx, data: WorkOrderPayload) -> Assessment:
    machine: Machine = await load_asset(ctx, KINDS["machine"], data.machine_id)
    risk = {"P1": Severity.HIGH, "P2": Severity.MEDIUM}.get(data.priority, Severity.LOW)
    path = str(machine.scope_path)
    title = f"Work order ({data.priority}): {_with_tag(data.title, machine.asset_tag)}"
    return Assessment("machine", machine.id, path, path, title, risk, machine=machine)


async def _assess_shutdown(ctx: Ctx, data: ShutdownPayload) -> Assessment:
    return await _assess_machine_action(ctx, data, Severity.HIGH, "Shut down {m.name} ({m.asset_tag})")


async def _assess_schedule(ctx: Ctx, data: SchedulePayload) -> Assessment:
    order = await ctx.session.get(ProductionOrder, data.production_order_id)
    if order is None or not ctx.principal.can_see("production_order:read", order.scope_path):
        raise NotFoundError("Production order not found")
    if order.status not in OPEN_ORDER_STATUSES:
        raise ValidationProblem(f"Production order {order.order_number} is {order.status}")
    order_path = str(order.scope_path)
    factory_path = ".".join(order_path.split(".")[:2])
    changes: list[str] = []
    escalations: list[str] = []
    if data.new_line_id is not None and data.new_line_id != order.line_id:
        line: ProductionLine = await load_asset(ctx, KINDS["line"], data.new_line_id)
        if not str(line.scope_path).startswith(factory_path + "."):
            raise ValidationProblem("The new line is in another factory")
        changes.append(f"to {line.code}")
        escalations.append("moves the order to another line")
    start = data.new_planned_start or order.planned_start
    end = start + (order.planned_end - order.planned_start)
    if data.new_planned_start is not None and data.new_planned_start != order.planned_start:
        changes.append(f"start {data.new_planned_start:%Y-%m-%d %H:%M} UTC")
        if end > order.due_at:
            escalations.append(f"ends after the due date ({order.due_at:%Y-%m-%d %H:%M} UTC)")
    if data.new_priority is not None and data.new_priority != order.priority:
        changes.append(f"priority {order.priority} → {data.new_priority}")
    if not changes:
        raise ValidationProblem("The request does not change the order")
    policy: dict[str, Any] = {"target_version": order.version}
    if escalations:  # matrix note 6: beyond one line's own schedule, a Plant Manager decides
        policy |= {"senior_roles": SENIOR_ROLES, "senior_reason": "The change " + " and ".join(escalations)}
    risk = Severity.HIGH if escalations else (Severity.MEDIUM if data.new_planned_start else Severity.LOW)
    return Assessment(
        "production_order",
        order.id,
        order_path,
        factory_path if escalations else order_path,
        f"Reschedule {order.order_number} ({order.sku}): {', '.join(changes)}",
        risk,
        policy=policy,
    )


async def _assess_purchase(ctx: Ctx, data: PurchasePayload) -> Assessment:
    factory: Factory = await load_asset(ctx, KINDS["factory"], data.factory_id)
    path = str(factory.scope_path)
    supplier = await ctx.session.get(Supplier, data.supplier_id)
    if supplier is None or not ctx.principal.can_see("supplier:read", supplier.scope_path):
        raise NotFoundError("Supplier not found")
    if supplier.status == "INACTIVE":
        raise ValidationProblem(f"Supplier {supplier.code} is inactive")
    ids = [line.inventory_item_id for line in data.lines]
    items = {
        i.id: i for i in (await ctx.session.execute(select(InventoryItem).where(InventoryItem.id.in_(ids)))).scalars()
    }
    amount = 0.0
    for line in data.lines:
        item = items.get(line.inventory_item_id)
        if item is None or item.factory_id != factory.id:
            raise ValidationProblem(f"Inventory item {line.inventory_item_id} is not stocked at {factory.code}")
        amount += line.quantity * (line.unit_price if line.unit_price is not None else item.unit_cost)
    amount = round(amount, 2)
    creating_roles = {r for r in ctx.principal.roles_granting("purchase_order:create", path) if r}
    spare_parts_only = bool(creating_roles) and creating_roles <= {"maintenance_manager"}  # matrix note 10
    if spare_parts_only and any(items[line.inventory_item_id].item_type != "SPARE_PART" for line in data.lines):
        raise ForbiddenError("Maintenance managers may requisition spare parts only")
    settings = await _org_settings(ctx)
    limits = {**DEFAULT_PURCHASE_LIMITS, **settings.get("purchase_approval_limits", {})}
    own_limit = purchase_limit(ctx, settings, path)
    # Matrix note 9: above the requester's own limit, two people approve; agents and requesters without approval
    # rights get a second approver above the largest delegated limit.
    threshold = own_limit if own_limit is not None else max(float(v) for v in limits.values())
    required = 2 if amount > threshold else 1
    risk = Severity.HIGH if amount > 100_000 else Severity.MEDIUM if amount > 25_000 else Severity.LOW
    n = len(data.lines)
    return Assessment(
        "factory",
        factory.id,
        path,
        path,
        f"Purchase from {supplier.name}: {n} line{'s' if n > 1 else ''}, {amount:,.2f} for {factory.code}",
        risk,
        amount=amount,
        required_approvals=required,
        policy={"approval_limit": "purchase_approval_limits"},
    )


async def _assess_adjustment(ctx: Ctx, data: AdjustmentPayload) -> Assessment:
    item = await ctx.session.get(InventoryItem, data.inventory_item_id)
    if item is None or not ctx.principal.can_see("inventory_item:read", item.scope_path):
        raise NotFoundError("Inventory item not found")
    if item.quantity_on_hand + data.quantity_delta < 0:
        raise ValidationProblem(f"Only {item.quantity_on_hand:g} {item.unit} of {item.sku} on hand")
    value = round(abs(data.quantity_delta) * item.unit_cost, 2)
    settings = await _org_settings(ctx)
    limit = float(settings.get("inventory_adjustment_value_limit", DEFAULT_ADJUSTMENT_VALUE_LIMIT))
    policy: dict[str, Any] = {}
    required = 1
    if value > limit:  # matrix note 11: above the value limit a Plant Manager approves as well
        required = 2
        policy = {"senior_roles": SENIOR_ROLES, "senior_reason": f"The adjustment's value exceeds {limit:,.0f}"}
    path = str(item.scope_path)
    sign = "+" if data.quantity_delta > 0 else ""
    return Assessment(
        "inventory_item",
        item.id,
        path,
        path,
        f"Adjust {item.sku} by {sign}{data.quantity_delta:g} {item.unit} (value {value:,.2f})",
        Severity.HIGH if value > limit else Severity.MEDIUM if data.quantity_delta < 0 else Severity.LOW,
        amount=value,
        required_approvals=required,
        policy=policy,
    )


async def _pending_for_target(ctx: Ctx, spec: ActionSpec, target_id: uuid.UUID) -> None:
    pending = (
        await ctx.session.execute(
            select(ApprovalRequest.id).where(
                ApprovalRequest.target_id == target_id,
                ApprovalRequest.action_type == spec.action_type,
                ApprovalRequest.status.in_(("PENDING", "APPROVED")),
            )
        )
    ).scalar()
    if pending is not None:
        raise ConflictError(f"An open {spec.action_type} request for this {spec.result_type} exists ({pending})")


async def _agent_check_machine(ctx: Ctx, spec: ActionSpec, data: Any, a: Assessment) -> None:
    severity = Severity.HIGH if spec.action_type == "MACHINE_SHUTDOWN" else Severity.LOW
    since = datetime.now(UTC) - SUPPORTING_ANOMALY_WINDOW
    severities = [s.value for s in Severity if s.rank >= severity.rank]
    supported = (
        await ctx.session.execute(
            select(
                exists().where(
                    MachineAnomaly.machine_id == a.target_id,
                    MachineAnomaly.window_start >= since,
                    MachineAnomaly.severity.in_(severities),
                )
            )
        )
    ).scalar_one()
    if not supported:
        raise ValidationProblem(f"No {severity.value}+ anomaly on this machine in the last 24 h supports the proposal")
    await _pending_for_target(ctx, spec, a.target_id)
    if spec.action_type == "MAINTENANCE_WORK_ORDER":
        open_wo = (
            await ctx.session.execute(
                select(WorkOrder.wo_number).where(
                    WorkOrder.machine_id == a.target_id, WorkOrder.status.in_(OPEN_WO_STATUSES)
                )
            )
        ).scalar()
        if open_wo is not None:
            raise ConflictError(f"Machine already has an open work order ({open_wo})")


async def _agent_check_target(ctx: Ctx, spec: ActionSpec, data: Any, a: Assessment) -> None:
    await _pending_for_target(ctx, spec, a.target_id)


async def _agent_check_purchase(ctx: Ctx, spec: ActionSpec, data: PurchasePayload, a: Assessment) -> None:
    ids = [line.inventory_item_id for line in data.lines]
    items = {
        i.id: i for i in (await ctx.session.execute(select(InventoryItem).where(InventoryItem.id.in_(ids)))).scalars()
    }
    for line in data.lines:
        item = items[line.inventory_item_id]
        ceiling = item.daily_usage * AGENT_PURCHASE_MAX_DAYS
        if line.quantity > ceiling:
            raise ValidationProblem(
                f"{item.sku}: {line.quantity:g} exceeds three months of typical usage ({ceiling:g} {item.unit})"
            )
        if line.unit_price is not None and line.unit_price > item.unit_cost * 1.5:
            raise ValidationProblem(f"{item.sku}: unit price is more than 150 % of the standard cost")
    open_for_item = (
        await ctx.session.execute(
            select(ApprovalRequest.id).where(
                ApprovalRequest.action_type == "PURCHASE_REQUEST",
                ApprovalRequest.status.in_(("PENDING", "APPROVED")),
                or_(*[ApprovalRequest.payload["lines"].contains([{"inventory_item_id": str(i)}]) for i in ids]),
            )
        )
    ).scalar()
    if open_for_item is not None:
        raise ConflictError(f"An open purchase request already covers one of these items ({open_for_item})")


ACTIONS: dict[str, ActionSpec] = {
    spec.action_type: spec
    for spec in (
        ActionSpec(
            "MAINTENANCE_WORK_ORDER",
            WorkOrderPayload,
            "maintenance_work_order:read",
            "maintenance_work_order:approve",
            timedelta(hours=24),
            _assess_work_order,
            _agent_check_machine,
            "maintenance_work_order",
        ),
        ActionSpec(
            "MACHINE_SHUTDOWN",
            ShutdownPayload,
            "machine_shutdown:read",
            "machine_shutdown:approve",
            timedelta(hours=1),
            _assess_shutdown,
            _agent_check_machine,
            "machine_shutdown",
        ),
        ActionSpec(
            "SCHEDULE_CHANGE",
            SchedulePayload,
            "production_schedule:read",
            "production_schedule:approve",
            timedelta(hours=8),
            _assess_schedule,
            _agent_check_target,
            "production_order",
        ),
        ActionSpec(
            "PURCHASE_REQUEST",
            PurchasePayload,
            "purchase_order:create",
            "purchase_order:approve",
            timedelta(hours=72),
            _assess_purchase,
            _agent_check_purchase,
            "purchase_order",
        ),
        ActionSpec(
            "INVENTORY_ADJUSTMENT",
            AdjustmentPayload,
            "inventory_adjustment:create",
            "inventory_adjustment:approve",
            timedelta(hours=72),
            _assess_adjustment,
            _agent_check_target,
            "inventory_movement",
        ),
    )
}


# ------------------------------------------------------------------ schemas


class ApprovalCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action_type: Literal[
        "MAINTENANCE_WORK_ORDER", "MACHINE_SHUTDOWN", "SCHEDULE_CHANGE", "PURCHASE_REQUEST", "INVENTORY_ADJUSTMENT"
    ]
    payload: dict[str, Any]
    justification: str = Field(min_length=3, max_length=4000)
    incident_id: uuid.UUID | None = None


class DecisionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    decision: Literal["APPROVE", "REJECT"]
    comment: str | None = Field(default=None, max_length=2000)


class DecisionOut(BaseModel):
    decided_by_user_id: uuid.UUID
    decided_by_name: str
    decision: str
    comment: str | None
    decided_at: datetime


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    action_type: str
    title: str
    status: str
    risk_level: str
    required_approvals: int
    target_type: str
    target_id: uuid.UUID
    amount: float | None
    policy: dict[str, Any]
    machine_id: uuid.UUID | None
    incident_id: uuid.UUID | None
    payload: dict[str, Any]
    justification: str
    evidence: list[Any]
    requested_by_user_id: uuid.UUID | None
    proposed_by_agent_run_id: uuid.UUID | None
    initiating_user_id: uuid.UUID | None
    expires_at: datetime
    created_at: datetime
    decided_at: datetime | None
    executed_at: datetime | None
    execution_result: dict[str, Any] | None
    version: int


class AgentRunRef(BaseModel):
    id: uuid.UUID
    agent_key: str
    status: str


class ApprovalDetailOut(ApprovalOut):
    requested_by_name: str | None
    decisions: list[DecisionOut]
    approvals_count: int
    can_decide: bool
    cannot_decide_reason: str | None
    can_approve: bool
    cannot_approve_reason: str | None
    agent_run: AgentRunRef | None
    work_order_id: uuid.UUID | None
    shutdown_id: uuid.UUID | None
    purchase_order_id: uuid.UUID | None
    inventory_movement_id: uuid.UUID | None


# ------------------------------------------------------------------ create


async def create_request(
    ctx: Ctx,
    *,
    action_type: str,
    payload: dict[str, Any],
    justification: str,
    incident_id: uuid.UUID | None = None,
    idempotency_key: str | None = None,
    agent: AgentOrigin | None = None,
    evidence: list[Any] | None = None,
) -> ApprovalRequest:
    spec = ACTIONS.get(action_type)
    if spec is None:
        raise ValidationProblem(f"Unknown action type {action_type}")
    try:
        data: Any = spec.payload_model.model_validate(payload)
    except ValidationError as exc:
        errors = [{"loc": ["payload", *e["loc"]], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        raise ValidationProblem("Invalid payload", errors=errors) from exc

    a = await spec.assess(ctx, data)
    await require(ctx, "approval_request:create", a.target_path, "approval_request", None)
    await require(ctx, spec.request_permission, a.target_path, "approval_request", None)

    incident: Incident | None = None
    if incident_id is not None:
        incident = await ctx.session.get(Incident, incident_id)
        if incident is None or not ctx.principal.can_see("incident:read", incident.scope_path):
            raise NotFoundError("Incident not found")
        incident_factory = ".".join(str(incident.scope_path).split(".")[:2])
        if a.factory_path != incident_factory:
            raise ValidationProblem(f"The {a.target_type.replace('_', ' ')} is not in the incident's factory")

    if idempotency_key:
        existing = (
            await ctx.session.execute(select(ApprovalRequest).where(ApprovalRequest.idempotency_key == idempotency_key))
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    if agent is not None:
        _check_agent_evidence(agent, evidence or [])
        await spec.agent_check(ctx, spec, data, a)

    is_user = ctx.principal.actor_type == ActorType.USER
    row = ApprovalRequest(
        organization_id=ctx.org_id,
        action_type=action_type,
        title=a.title[:300],
        scope_path=a.scope_path,
        machine_id=a.machine.id if a.machine else None,
        target_type=a.target_type,
        target_id=a.target_id,
        amount=a.amount,
        policy=a.policy,
        incident_id=incident_id,
        payload=data.model_dump(mode="json"),
        risk_level=a.risk.value,
        required_approvals=a.required_approvals,
        requested_by_user_id=ctx.principal.user_id if is_user else None,
        proposed_by_agent_run_id=agent.run_id if agent else None,
        initiating_user_id=agent.initiating_user_id if agent else ctx.principal.user_id,
        justification=justification,
        evidence=evidence or [],
        expires_at=datetime.now(UTC) + spec.expiry,
        idempotency_key=idempotency_key,
        # Execution continues this trace (the agent run's, or the requesting user's) after the decision.
        traceparent=telemetry.current_traceparent(),
    )
    ctx.session.add(row)
    try:
        async with ctx.session.begin_nested():
            await ctx.session.flush()
    except IntegrityError as exc:
        raise ConflictError("An identical approval request already exists") from exc
    await audit.record(
        ctx,
        "approval.request",
        "approval_request",
        row.id,
        details={
            "action_type": action_type,
            "risk_level": row.risk_level,
            "target": f"{a.target_type}:{a.target_id}",
            "amount": a.amount,
            "required_approvals": a.required_approvals,
            "agent_run_id": str(agent.run_id) if agent else None,
        },
    )
    await publish(
        ctx.session,
        "approval-events",
        CloudEvent.wrap(
            ApprovalRequested(
                approval_request_id=row.id,
                action_type=action_type,
                risk_level=Severity(row.risk_level),
                scope_path=str(row.scope_path),
                expires_at=row.expires_at,
                proposed_by_agent_run_id=row.proposed_by_agent_run_id,
            ),
            type="com.factorypulse.approval.requested.v1",
            source=SOURCE,
            orgid=ctx.org_id,
            subject=f"approvals/{row.id}",
        ),
        key=f"approval:{row.id}",
    )
    return row


def _check_agent_evidence(agent: AgentOrigin, evidence: list[Any]) -> None:
    """Every agent proposal cites tool results from its own run (doc 06 §5.4-5)."""
    cited = {str(e["ref"]) if isinstance(e, dict) else str(e) for e in evidence}
    if not cited:
        raise ValidationProblem("A proposal must cite evidence (tool results) from this run")
    unknown = cited - agent.evidence_refs
    if unknown:
        raise ValidationProblem(f"Evidence references not produced by this run: {sorted(unknown)[:5]}")


# ------------------------------------------------------------------ read


async def _load(ctx: Ctx, approval_id: uuid.UUID, *, for_update: bool = False) -> ApprovalRequest:
    stmt = select(ApprovalRequest).where(ApprovalRequest.id == approval_id)
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    row = (await ctx.session.execute(stmt)).scalar_one_or_none()
    if row is None or not ctx.principal.has("approval_request:read", row.scope_path):
        raise NotFoundError("Approval request not found")
    return row


async def _decision_block(ctx: Ctx, row: ApprovalRequest, decided_by: set[uuid.UUID]) -> str | None:
    """Why the caller may not decide this request now, or ``None``. Mirrors the checks in ``decide``."""
    p = ctx.principal
    if p.actor_type != ActorType.USER:
        return "Only people can decide approval requests"
    if row.status != "PENDING":
        return f"The request is {row.status}"
    if row.expires_at <= datetime.now(UTC):
        return "The request has expired"
    spec = ACTIONS[row.action_type]
    if not p.has(spec.approve_permission, row.scope_path):
        return f"Requires {spec.approve_permission} for this {row.target_type.replace('_', ' ')}"
    if row.requested_by_user_id == p.user_id:
        return "You requested this action and cannot approve it"
    if row.risk_level in ("HIGH", "CRITICAL") and row.initiating_user_id == p.user_id:
        return "You initiated the agent run that proposed this high-risk action and cannot approve it"
    if p.user_id in decided_by:
        return "You have already decided this request"
    return None


async def _approve_block(ctx: Ctx, row: ApprovalRequest, approver_ids: list[uuid.UUID]) -> str | None:
    """Why the caller may not *approve* (rejecting stays open to anyone who may decide): attribute conditions
    fixed in ``row.policy`` at submission (matrix notes 6, 9, 11)."""
    policy = row.policy or {}
    path = str(row.scope_path)
    if policy.get("approval_limit") and row.amount is not None:
        limit = purchase_limit(ctx, await _org_settings(ctx), path)
        if limit is None or row.amount > limit:
            shown = "" if limit is None else f" ({limit:,.0f})"
            return f"The amount ({row.amount:,.2f}) is above your purchase approval limit{shown}"
    senior = policy.get("senior_roles")
    if senior and row.required_approvals - len(approver_ids) <= 1:  # this approval would complete the request
        spec = ACTIONS[row.action_type]
        mine = {r for r in ctx.principal.roles_granting(spec.approve_permission, path) if r}
        if not mine & set(senior) and not await _senior_among(ctx, approver_ids, senior, path):
            return f"{policy.get('senior_reason', 'This request')}, so a Plant Manager must be among the approvers"
    return None


async def _senior_among(ctx: Ctx, user_ids: list[uuid.UUID], roles: list[str], path: str) -> bool:
    if not user_ids:
        return False
    found = (
        await ctx.session.execute(
            select(
                exists().where(
                    RoleAssignment.user_id.in_(user_ids),
                    RoleAssignment.role_key.in_(roles),
                    RoleAssignment.scope_path.op("@>")(cast(path, Ltree())),
                    or_(RoleAssignment.expires_at.is_(None), RoleAssignment.expires_at > func.now()),
                )
            )
        )
    ).scalar_one()
    return bool(found)


async def get_approval(ctx: Ctx, approval_id: uuid.UUID) -> ApprovalDetailOut:
    row = await _load(ctx, approval_id)
    return await _detail(ctx, row)


async def _detail(ctx: Ctx, row: ApprovalRequest) -> ApprovalDetailOut:
    decisions = (
        await ctx.session.execute(
            select(ApprovalDecision, User.display_name)
            .join(User, User.id == ApprovalDecision.decided_by_user_id)
            .where(ApprovalDecision.approval_request_id == row.id)
            .order_by(ApprovalDecision.decided_at)
        )
    ).all()
    requested_by_name = None
    if row.requested_by_user_id:
        requested_by_name = (
            await ctx.session.execute(select(User.display_name).where(User.id == row.requested_by_user_id))
        ).scalar()
    run = None
    if row.proposed_by_agent_run_id:
        r = await ctx.session.get(AgentRun, row.proposed_by_agent_run_id)
        if r is not None:
            run = AgentRunRef(id=r.id, agent_key=r.agent_key, status=r.status)
    reason = await _decision_block(ctx, row, {d.decided_by_user_id for d, _ in decisions})
    approvers = [d.decided_by_user_id for d, _ in decisions if d.decision == "APPROVE"]
    approve_reason = reason or await _approve_block(ctx, row, approvers)
    results = {
        k: (await ctx.session.execute(select(m.id).where(m.approval_request_id == row.id))).scalar()
        for k, m in (
            ("wo", WorkOrder),
            ("sd", MachineShutdown),
            ("po", PurchaseOrder),
            ("mv", InventoryMovement),
        )
    }
    return ApprovalDetailOut(
        **ApprovalOut.model_validate(row).model_dump(),
        requested_by_name=requested_by_name,
        decisions=[
            DecisionOut(
                decided_by_user_id=d.decided_by_user_id,
                decided_by_name=name,
                decision=d.decision,
                comment=d.comment,
                decided_at=d.decided_at,
            )
            for d, name in decisions
        ],
        approvals_count=sum(1 for d, _ in decisions if d.decision == "APPROVE"),
        can_decide=reason is None,
        cannot_decide_reason=reason,
        can_approve=approve_reason is None,
        cannot_approve_reason=approve_reason,
        agent_run=run,
        work_order_id=results["wo"],
        shutdown_id=results["sd"],
        purchase_order_id=results["po"],
        inventory_movement_id=results["mv"],
    )


async def list_approvals(
    ctx: Ctx,
    *,
    status: str | None,
    action_type: str | None,
    incident_id: uuid.UUID | None,
    agent_run_id: uuid.UUID | None,
    pending_my_decision: bool,
    cursor: str | None,
    limit: int,
) -> Page[ApprovalRequest]:
    stmt = select(ApprovalRequest)
    predicate = scope_filter(ApprovalRequest.scope_path, ctx.principal.allowed_paths("approval_request:read"))
    if predicate is not None:
        stmt = stmt.where(predicate)
    if status:
        stmt = stmt.where(ApprovalRequest.status == status)
    if action_type:
        stmt = stmt.where(ApprovalRequest.action_type == action_type)
    if incident_id:
        stmt = stmt.where(ApprovalRequest.incident_id == incident_id)
    if agent_run_id:
        # A run's proposals include those of its specialist child runs (the orchestrator proposes nothing itself).
        children = select(AgentRun.id).where(AgentRun.parent_run_id == agent_run_id)
        stmt = stmt.where(
            or_(
                ApprovalRequest.proposed_by_agent_run_id == agent_run_id,
                ApprovalRequest.proposed_by_agent_run_id.in_(children),
            )
        )
    if pending_my_decision:
        me = ctx.principal.user_id
        decidable = []
        for spec in ACTIONS.values():
            paths = ctx.principal.allowed_paths(spec.approve_permission)
            if paths == []:
                continue
            clause = ApprovalRequest.action_type == spec.action_type
            scoped = scope_filter(ApprovalRequest.scope_path, paths)
            decidable.append(and_(clause, scoped) if scoped is not None else clause)
        if not decidable:
            return Page([], None)
        stmt = stmt.where(
            ApprovalRequest.status == "PENDING",
            ApprovalRequest.expires_at > func.now(),
            or_(*decidable),
            or_(ApprovalRequest.requested_by_user_id.is_(None), ApprovalRequest.requested_by_user_id != me),
            ~and_(
                ApprovalRequest.risk_level.in_(("HIGH", "CRITICAL")),
                ApprovalRequest.initiating_user_id.is_not(None),
                ApprovalRequest.initiating_user_id == me,
            ),
            ~exists().where(
                ApprovalDecision.approval_request_id == ApprovalRequest.id, ApprovalDecision.decided_by_user_id == me
            ),
        )
    stmt = newest_first(stmt, ApprovalRequest.created_at, ApprovalRequest.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.created_at, r.id))


# ------------------------------------------------------------------ decide / cancel / retry


async def _dispatch_execution(ctx: Ctx, row: ApprovalRequest) -> None:
    """Queue execution as a continuation of the request's trace, linked to the decision's own trace.

    The trace that produced the proposal (reading → anomaly → incident → agent run → proposal) is the one an
    operator follows, so execution joins it; the approver's HTTP request is attached as a span link, which is how
    the human decision shows up without merging two unrelated request traces."""
    with telemetry.span(
        "approval.dispatch",
        parent=row.traceparent or True,
        kind=SpanKind.PRODUCER,
        links=telemetry.link_to_current({"factorypulse.link": "approval.decision"}),
        attributes={
            "factorypulse.approval_request_id": str(row.id),
            "factorypulse.action_type": row.action_type,
            "factorypulse.org_id": str(row.organization_id),
        },
    ):
        await publish(
            ctx.session, "action-execution", _execution_message(row, row.execution_attempts), key=f"approval:{row.id}"
        )


def _execution_message(row: ApprovalRequest, attempt: int) -> CloudEvent:
    key = f"approval:{row.id}:execute"
    return CloudEvent.wrap(
        ActionExecute(
            approval_request_id=row.id, action_type=row.action_type, payload=row.payload, idempotency_key=key
        ),
        type="com.factorypulse.action.execute.v1",
        source=SOURCE,
        orgid=row.organization_id,
        subject=f"approvals/{row.id}",
        id=uuid.uuid5(uuid.NAMESPACE_URL, f"{key}:{attempt}"),
        idempotencykey=key,
    )


async def decide(ctx: Ctx, approval_id: uuid.UUID, data: DecisionIn, if_match: int) -> ApprovalDetailOut:
    row = await _load(ctx, approval_id, for_update=True)
    p = ctx.principal
    spec = ACTIONS[row.action_type]
    if p.actor_type != ActorType.USER:
        raise ForbiddenError("Only people can decide approval requests")
    await require(ctx, spec.approve_permission, row.scope_path, "approval_request", row.id)
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    if row.status != "PENDING":
        raise ConflictError(f"The request is {row.status}")
    if row.expires_at <= datetime.now(UTC):
        raise ConflictError("The request has expired")
    if row.requested_by_user_id == p.user_id:
        await audit.record_denial(ctx, spec.approve_permission, "approval_request", row.id)
        raise SeparationOfDutiesError("You requested this action and cannot approve it.")
    if row.risk_level in ("HIGH", "CRITICAL") and row.initiating_user_id == p.user_id:
        await audit.record_denial(ctx, spec.approve_permission, "approval_request", row.id)
        raise SeparationOfDutiesError(
            "You initiated the agent run that proposed this high-risk action and cannot approve it."
        )
    already = (
        await ctx.session.execute(
            select(ApprovalDecision.id).where(
                ApprovalDecision.approval_request_id == row.id, ApprovalDecision.decided_by_user_id == p.user_id
            )
        )
    ).scalar()
    if already is not None:
        raise SeparationOfDutiesError("You have already decided this request.")
    if data.decision == "APPROVE":
        approvers = list(
            (
                await ctx.session.execute(
                    select(ApprovalDecision.decided_by_user_id).where(
                        ApprovalDecision.approval_request_id == row.id, ApprovalDecision.decision == "APPROVE"
                    )
                )
            ).scalars()
        )
        blocked = await _approve_block(ctx, row, approvers)
        if blocked is not None:
            await audit.record_denial(ctx, spec.approve_permission, "approval_request", row.id)
            raise ForbiddenError(blocked)

    ctx.session.add(
        ApprovalDecision(
            organization_id=ctx.org_id,
            approval_request_id=row.id,
            decided_by_user_id=p.user_id,
            decision=data.decision,
            comment=data.comment,
        )
    )
    await ctx.session.flush()
    if data.decision == "REJECT":
        row.status = "REJECTED"
    else:
        approvals = (
            await ctx.session.execute(
                select(func.count()).where(
                    ApprovalDecision.approval_request_id == row.id, ApprovalDecision.decision == "APPROVE"
                )
            )
        ).scalar_one()
        if approvals >= row.required_approvals:
            row.status = "APPROVED"
    if row.status != "PENDING":
        row.decided_at = datetime.now(UTC)
        telemetry.approval_decision_s.record(
            (row.decided_at - row.created_at).total_seconds(), {"action_type": row.action_type, "status": row.status}
        )
    row.version += 1
    row.updated_at = datetime.now(UTC)
    await ctx.session.flush()
    await audit.record(
        ctx,
        "approval.decide",
        "approval_request",
        row.id,
        details={"decision": data.decision, "status_after": row.status, "comment": data.comment},
    )
    await publish(
        ctx.session,
        "approval-events",
        CloudEvent.wrap(
            ApprovalDecided(
                approval_request_id=row.id,
                decision=data.decision,
                decided_by_user_id=p.user_id,
                status_after=row.status,
            ),
            type="com.factorypulse.approval.decided.v1",
            source=SOURCE,
            orgid=ctx.org_id,
            subject=f"approvals/{row.id}",
        ),
        key=f"approval:{row.id}",
    )
    if row.status == "APPROVED":
        await _dispatch_execution(ctx, row)
    return await _detail(ctx, row)


async def cancel(ctx: Ctx, approval_id: uuid.UUID, if_match: int) -> ApprovalDetailOut:
    row = await _load(ctx, approval_id, for_update=True)
    if row.requested_by_user_id != ctx.principal.user_id:
        await audit.record_denial(ctx, "approval_request:cancel", "approval_request", row.id)
        raise ForbiddenError("Only the requester can cancel a request")
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    if row.status != "PENDING":
        raise ConflictError(f"The request is {row.status}")
    row.status = "CANCELLED"
    row.version += 1
    row.updated_at = datetime.now(UTC)
    await ctx.session.flush()
    await audit.record(ctx, "approval.cancel", "approval_request", row.id)
    return await _detail(ctx, row)


async def retry_execution(ctx: Ctx, approval_id: uuid.UUID, if_match: int) -> ApprovalDetailOut:
    row = await _load(ctx, approval_id, for_update=True)
    spec = ACTIONS[row.action_type]
    await require(ctx, spec.approve_permission, row.scope_path, "approval_request", row.id)
    if row.version != if_match:
        raise PreconditionFailedError(f"Current version is {row.version}")
    if row.status != "EXECUTION_FAILED":
        raise ConflictError("Only failed executions can be retried")
    row.status = "APPROVED"
    row.version += 1
    row.updated_at = datetime.now(UTC)
    await ctx.session.flush()
    await audit.record(ctx, "approval.retry_execution", "approval_request", row.id)
    await _dispatch_execution(ctx, row)
    return await _detail(ctx, row)
