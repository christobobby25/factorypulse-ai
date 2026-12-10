"""Approval workflow (doc 03 §5): requests from users or agents, human decisions with separation of duties, and
the hand-off to the action executor.

Every rule here is also enforced in the database (migration 0003): requester ≠ approver and initiator ≠ approver
for high-risk agent proposals (trigger), one vote per approver (unique), only valid state transitions (trigger),
approvals counted before APPROVED (trigger), and agents can never decide (decisions reference ``users``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from opentelemetry.trace import SpanKind
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import and_, exists, func, or_, select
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
    Incident,
    Machine,
    MachineAnomaly,
    MachineShutdown,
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


# ------------------------------------------------------------------ action types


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


@dataclass(frozen=True)
class ActionSpec:
    action_type: str
    payload_model: type[BaseModel]
    request_permission: str  # needed (with approval_request:create) to submit
    approve_permission: str  # needed at decision time, over the request's scope
    expiry: timedelta
    risk: Callable[[Any], Severity]
    title: Callable[[Any, Machine], str]
    needs_supporting_anomaly: Severity  # agent proposals: minimum severity of a recent anomaly on the machine


def _with_tag(title: str, asset_tag: str) -> str:
    return title if asset_tag in title else f"{title} — {asset_tag}"


ACTIONS: dict[str, ActionSpec] = {
    "MAINTENANCE_WORK_ORDER": ActionSpec(
        action_type="MAINTENANCE_WORK_ORDER",
        payload_model=WorkOrderPayload,
        request_permission="maintenance_work_order:read",
        approve_permission="maintenance_work_order:approve",
        expiry=timedelta(hours=24),
        risk=lambda p: {"P1": Severity.HIGH, "P2": Severity.MEDIUM}.get(p.priority, Severity.LOW),
        title=lambda p, m: f"Work order ({p.priority}): {_with_tag(p.title, m.asset_tag)}",
        needs_supporting_anomaly=Severity.LOW,
    ),
    "MACHINE_SHUTDOWN": ActionSpec(
        action_type="MACHINE_SHUTDOWN",
        payload_model=ShutdownPayload,
        request_permission="machine_shutdown:read",
        approve_permission="machine_shutdown:approve",
        expiry=timedelta(hours=1),
        risk=lambda p: Severity.HIGH,
        title=lambda p, m: f"Shut down {m.name} ({m.asset_tag})",
        needs_supporting_anomaly=Severity.HIGH,
    ),
}
DEFERRED_ACTIONS = ("SCHEDULE_CHANGE", "PURCHASE_REQUEST", "INVENTORY_ADJUSTMENT")  # M6


@dataclass(frozen=True)
class AgentOrigin:
    """Set when an agent tool submits the request: the run, its initiator, and the evidence it may cite."""

    run_id: uuid.UUID
    initiating_user_id: uuid.UUID | None
    evidence_refs: frozenset[str] = field(default_factory=frozenset)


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
    agent_run: AgentRunRef | None
    work_order_id: uuid.UUID | None
    shutdown_id: uuid.UUID | None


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
        if action_type in DEFERRED_ACTIONS:
            raise ValidationProblem(f"{action_type} approvals are not available yet (milestone 6)")
        raise ValidationProblem(f"Unknown action type {action_type}")
    try:
        data: Any = spec.payload_model.model_validate(payload)
    except ValidationError as exc:
        errors = [{"loc": ["payload", *e["loc"]], "msg": e["msg"], "type": e["type"]} for e in exc.errors()]
        raise ValidationProblem("Invalid payload", errors=errors) from exc

    machine: Machine = await load_asset(ctx, KINDS["machine"], data.machine_id)
    await require(ctx, "approval_request:create", machine.scope_path, "approval_request", None)
    await require(ctx, spec.request_permission, machine.scope_path, "approval_request", None)

    incident: Incident | None = None
    if incident_id is not None:
        incident = await ctx.session.get(Incident, incident_id)
        if incident is None or not ctx.principal.can_see("incident:read", incident.scope_path):
            raise NotFoundError("Incident not found")
        factory_path = ".".join(str(incident.scope_path).split(".")[:2])
        if not str(machine.scope_path).startswith(factory_path + "."):
            raise ValidationProblem("The machine is not in the incident's factory")

    if idempotency_key:
        existing = (
            await ctx.session.execute(select(ApprovalRequest).where(ApprovalRequest.idempotency_key == idempotency_key))
        ).scalar_one_or_none()
        if existing is not None:
            return existing

    if agent is not None:
        await _validate_agent_proposal(ctx, spec, machine, incident, agent, evidence or [])

    is_user = ctx.principal.actor_type == ActorType.USER
    row = ApprovalRequest(
        organization_id=ctx.org_id,
        action_type=action_type,
        title=spec.title(data, machine)[:300],
        scope_path=machine.scope_path,
        machine_id=machine.id,
        incident_id=incident_id,
        payload=data.model_dump(mode="json"),
        risk_level=spec.risk(data).value,
        required_approvals=1,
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
            "machine_id": str(machine.id),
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


async def _validate_agent_proposal(
    ctx: Ctx, spec: ActionSpec, machine: Machine, incident: Incident | None, agent: AgentOrigin, evidence: list[Any]
) -> None:
    """Deterministic action validators (doc 06 §5.4). They run whatever the model claims."""
    cited = {str(e["ref"]) if isinstance(e, dict) else str(e) for e in evidence}
    if not cited:
        raise ValidationProblem("A proposal must cite evidence (tool results) from this run")
    unknown = cited - agent.evidence_refs
    if unknown:
        raise ValidationProblem(f"Evidence references not produced by this run: {sorted(unknown)[:5]}")
    since = datetime.now(UTC) - SUPPORTING_ANOMALY_WINDOW
    severities = [s.value for s in Severity if s.rank >= spec.needs_supporting_anomaly.rank]
    supported = (
        await ctx.session.execute(
            select(
                exists().where(
                    MachineAnomaly.machine_id == machine.id,
                    MachineAnomaly.window_start >= since,
                    MachineAnomaly.severity.in_(severities),
                )
            )
        )
    ).scalar_one()
    if not supported:
        raise ValidationProblem(
            f"No {spec.needs_supporting_anomaly.value}+ anomaly on this machine in the last 24 h supports the proposal"
        )
    pending = (
        await ctx.session.execute(
            select(ApprovalRequest.id).where(
                ApprovalRequest.machine_id == machine.id,
                ApprovalRequest.action_type == spec.action_type,
                ApprovalRequest.status.in_(("PENDING", "APPROVED")),
            )
        )
    ).scalar()
    if pending is not None:
        raise ConflictError(f"An open {spec.action_type} request for this machine already exists ({pending})")
    if spec.action_type == "MAINTENANCE_WORK_ORDER":
        open_wo = (
            await ctx.session.execute(
                select(WorkOrder.wo_number).where(
                    WorkOrder.machine_id == machine.id, WorkOrder.status.in_(OPEN_WO_STATUSES)
                )
            )
        ).scalar()
        if open_wo is not None:
            raise ConflictError(f"Machine already has an open work order ({open_wo})")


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
        return f"Requires {spec.approve_permission} for this machine"
    if row.requested_by_user_id == p.user_id:
        return "You requested this action and cannot approve it"
    if row.risk_level in ("HIGH", "CRITICAL") and row.initiating_user_id == p.user_id:
        return "You initiated the agent run that proposed this high-risk action and cannot approve it"
    if p.user_id in decided_by:
        return "You have already decided this request"
    return None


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
    wo_id = (await ctx.session.execute(select(WorkOrder.id).where(WorkOrder.approval_request_id == row.id))).scalar()
    sd_id = (
        await ctx.session.execute(select(MachineShutdown.id).where(MachineShutdown.approval_request_id == row.id))
    ).scalar()
    reason = await _decision_block(ctx, row, {d.decided_by_user_id for d, _ in decisions})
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
        agent_run=run,
        work_order_id=wo_id,
        shutdown_id=sd_id,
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
        stmt = stmt.where(ApprovalRequest.proposed_by_agent_run_id == agent_run_id)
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
