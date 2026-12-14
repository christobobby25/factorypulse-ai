"""Agent runs through the API (doc 05 §2.7): start, follow, cancel.

Visibility mirrors incidents: a run's summary is visible to anyone who can see its subject (``can_see``), but the
full trace (tool arguments and results) needs ``agent_run:read`` over the run's whole scope, because a run on a
factory-wide incident may have read data from lines the caller cannot see.

Orchestrator runs delegate to specialists as child runs (``parent_run_id``). Lists show top-level runs unless
``include_children`` is set; a run's detail lists its children, each with its own trace and findings.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, text

from factorypulse.agents.definitions import resolve
from factorypulse.agents.service import create_run
from factorypulse.authz.engine import org_path
from factorypulse.core import telemetry
from factorypulse.core.errors import (
    ConflictError,
    ForbiddenError,
    NotFoundError,
    RateLimitedError,
    ValidationProblem,
)
from factorypulse.core.ids import uuid7
from factorypulse.db.models import AgentDefinition, AgentRun, AgentStep, Incident, Machine, User
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.assets import _load as load_asset
from factorypulse.domain.common import require, scope_filter
from factorypulse.domain.context import Ctx
from factorypulse.domain.operations import Page, keyset_page, newest_first

TERMINAL = ("SUCCEEDED", "FAILED", "TIMED_OUT", "CANCELLED", "BUDGET_EXCEEDED")


AgentKey = Literal["orchestrator", "maintenance", "production", "quality", "supply_chain"]


class RunContextIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    incident_id: uuid.UUID | None = None
    machine_id: uuid.UUID | None = None
    line_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = None


class AgentRunCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_key: AgentKey | None = Field(default=None, description="Default: the orchestrator, which delegates")
    question: str = Field(min_length=3, max_length=2000)
    context: RunContextIn = Field(default_factory=RunContextIn)


class AgentRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    agent_key: str
    agent_definition_id: uuid.UUID
    parent_run_id: uuid.UUID | None
    incident_id: uuid.UUID | None
    trigger: str
    initiated_by_user_id: uuid.UUID | None
    status: str
    input: dict[str, Any]
    output: dict[str, Any] | None
    error: str | None
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    step_count: int
    attempts: int
    cancel_requested: bool
    queued_at: datetime
    started_at: datetime | None
    ended_at: datetime | None
    version: int


class ChildRunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    agent_key: str
    status: str
    error: str | None
    step_count: int
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    started_at: datetime | None
    ended_at: datetime | None


class AgentRunDetailOut(AgentRunOut):
    definition_version: str
    model_deployment: str
    initiated_by_name: str | None
    can_view_trace: bool
    children: list[ChildRunOut] = Field(default_factory=list, description="Specialist runs this run delegated to")


class AgentStepOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    attempt: int
    seq: int
    kind: str
    tool_key: str | None
    tool_call_id: str | None
    arguments: dict[str, Any] | None
    result_summary: dict[str, Any] | None
    authz_decision: str | None
    latency_ms: int | None
    error: str | None
    model: str | None
    prompt_tokens: int
    completion_tokens: int
    created_at: datetime


class AgentDefinitionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    agent_key: str
    version: str
    model_deployment: str
    prompt_sha256: str
    tool_keys: list[str]
    limits: dict[str, Any]
    active: bool


async def _target(ctx: Ctx, context: RunContextIn) -> tuple[str, Incident | None, Machine | None]:
    """The run's scope: the narrowest subject given (incident, else machine, else line, else factory)."""
    incident = machine = None
    path = org_path(ctx.org_id)
    for kind, value in (("factory", context.factory_id), ("line", context.line_id)):
        if value:
            path = str((await load_asset(ctx, KINDS[kind], value)).scope_path)
    if context.machine_id:
        machine = await load_asset(ctx, KINDS["machine"], context.machine_id)
        path = str(machine.scope_path)
    if context.incident_id:
        incident = await ctx.session.get(Incident, context.incident_id)
        if incident is None or not ctx.principal.can_see("incident:read", incident.scope_path):
            raise NotFoundError("Incident not found")
        path = str(incident.scope_path)
    return path, incident, machine


async def _user_run_limit(ctx: Ctx, idempotency_key: str) -> None:
    """At most ``rate_limit_agent_runs_per_minute`` new runs per user per minute (doc 07 §6), counted in the
    database so the limit holds across API replicas. Repeating an idempotent request is not a new run."""
    settings = ctx.db.settings
    if not settings.rate_limit_enabled:
        return
    if await ctx.session.scalar(text("SELECT 1 FROM agent_runs WHERE idempotency_key = :k"), {"k": idempotency_key}):
        return
    await ctx.session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"), {"k": f"agent-runs:{ctx.principal.user_id}"}
    )
    row = (
        await ctx.session.execute(
            text("""SELECT count(*) AS n, min(queued_at) AS oldest FROM agent_runs
                    WHERE initiated_by_user_id = :u AND parent_run_id IS NULL
                      AND queued_at > now() - interval '1 minute'"""),
            {"u": ctx.principal.user_id},
        )
    ).one()
    limit = settings.rate_limit_agent_runs_per_minute
    if row.n >= limit:
        wait = 60 - (datetime.now(UTC) - row.oldest).total_seconds()
        telemetry.rate_limited.add(1, {"limiter": "agent_runs"})
        raise RateLimitedError(f"At most {limit} agent runs per minute per user", retry_after=max(wait, 1.0))


async def start_run(ctx: Ctx, data: AgentRunCreate, idempotency_key: str | None) -> AgentRun:
    if not any(data.context.model_dump().values()):
        raise ValidationProblem("Give a subject: context.incident_id, machine_id, line_id or factory_id")
    path, incident, _ = await _target(ctx, data.context)
    await require(ctx, "agent_run:execute", path, "agent_run", None)
    spec = resolve(data.agent_key or "orchestrator")
    key = f"user:{ctx.principal.user_id}:{idempotency_key}" if idempotency_key else f"user-run:{uuid7()}"
    context = {k: str(v) for k, v in data.context.model_dump().items() if v is not None}
    await _user_run_limit(ctx, key)
    run_id, _, _ = await create_run(
        ctx.session,
        org_id=ctx.org_id,
        spec=spec,
        trigger="USER",
        scope_path=path,
        idempotency_key=key,
        input={"question": data.question, "context": context},
        incident_id=incident.id if incident else None,
        initiated_by_user_id=ctx.principal.user_id,
    )
    row = await ctx.session.get(AgentRun, run_id)
    assert row is not None
    return row


async def investigate_incident(ctx: Ctx, incident_id: uuid.UUID) -> AgentRun:
    """``POST /incidents/{id}/investigate``. Repeated clicks within 15 minutes return the same run."""
    incident = await ctx.session.get(Incident, incident_id)
    if incident is None or not ctx.principal.can_see("incident:read", incident.scope_path):
        raise NotFoundError("Incident not found")
    await require(ctx, "agent_run:execute", incident.scope_path, "agent_run", None)
    bucket = int(datetime.now(UTC).timestamp() // 900)
    spec = resolve("orchestrator")
    key = f"investigate:{incident_id}:{ctx.principal.user_id}:{bucket}"
    await _user_run_limit(ctx, key)
    run_id, _, _ = await create_run(
        ctx.session,
        org_id=ctx.org_id,
        spec=spec,
        trigger="USER",
        scope_path=str(incident.scope_path),
        idempotency_key=key,
        input={
            "question": "Investigate this incident and build a recovery plan.",
            "context": {"incident_id": str(incident_id)},
        },
        incident_id=incident_id,
        initiated_by_user_id=ctx.principal.user_id,
    )
    row = await ctx.session.get(AgentRun, run_id)
    assert row is not None
    return row


async def _load(ctx: Ctx, run_id: uuid.UUID) -> AgentRun:
    row = await ctx.session.get(AgentRun, run_id)
    if row is None or not ctx.principal.can_see("agent_run:read", row.scope_path):
        raise NotFoundError("Agent run not found")
    return row


async def get_run(ctx: Ctx, run_id: uuid.UUID) -> AgentRunDetailOut:
    row = await _load(ctx, run_id)
    definition = await ctx.session.get(AgentDefinition, row.agent_definition_id)
    children = (
        await ctx.session.execute(
            select(AgentRun).where(AgentRun.parent_run_id == row.id).order_by(AgentRun.queued_at, AgentRun.id)
        )
    ).scalars()
    name = None
    if row.initiated_by_user_id:
        name = (
            await ctx.session.execute(select(User.display_name).where(User.id == row.initiated_by_user_id))
        ).scalar()
    return AgentRunDetailOut(
        **AgentRunOut.model_validate(row).model_dump(),
        definition_version=definition.version if definition else "?",
        model_deployment=definition.model_deployment if definition else "?",
        initiated_by_name=name,
        can_view_trace=ctx.principal.has("agent_run:read", row.scope_path),
        children=[ChildRunOut.model_validate(c) for c in children],
    )


async def list_steps(ctx: Ctx, run_id: uuid.UUID) -> list[AgentStep]:
    row = await _load(ctx, run_id)
    await require(ctx, "agent_run:read", row.scope_path, "agent_run", run_id)
    rows = await ctx.session.execute(
        select(AgentStep).where(AgentStep.agent_run_id == run_id).order_by(AgentStep.attempt, AgentStep.seq).limit(500)
    )
    return list(rows.scalars())


async def list_runs(
    ctx: Ctx,
    *,
    incident_id: uuid.UUID | None,
    status: str | None,
    agent_key: str | None,
    mine: bool,
    cursor: str | None,
    limit: int,
    include_children: bool = False,
) -> Page[AgentRun]:
    stmt = select(AgentRun)
    predicate = scope_filter(AgentRun.scope_path, ctx.principal.allowed_paths("agent_run:read"), include_ancestors=True)
    if predicate is not None:
        stmt = stmt.where(predicate)
    if not include_children and agent_key is None:
        stmt = stmt.where(AgentRun.parent_run_id.is_(None))
    if incident_id:
        stmt = stmt.where(AgentRun.incident_id == incident_id)
    if status:
        stmt = stmt.where(AgentRun.status == status)
    if agent_key:
        stmt = stmt.where(AgentRun.agent_key == agent_key)
    if mine:
        stmt = stmt.where(AgentRun.initiated_by_user_id == ctx.principal.user_id)
    stmt = newest_first(stmt, AgentRun.queued_at, AgentRun.id, cursor, limit)
    rows = list((await ctx.session.execute(stmt)).scalars())
    return keyset_page(rows, limit, lambda r: (r.queued_at, r.id))


async def cancel_run(ctx: Ctx, run_id: uuid.UUID) -> AgentRun:
    row = await _load(ctx, run_id)
    await ctx.session.refresh(row, with_for_update=True)  # serialize with the worker's claim
    is_initiator = row.initiated_by_user_id == ctx.principal.user_id
    if not is_initiator and not ctx.principal.has("incident:update", row.scope_path):
        await audit.record_denial(ctx, "agent_run:cancel", "agent_run", run_id)
        raise ForbiddenError("Only the initiator or a manager of this scope can cancel the run")
    await require(ctx, "agent_run:execute", row.scope_path, "agent_run", run_id)
    if row.status in TERMINAL:
        raise ConflictError(f"The run is already {row.status}")
    if row.status == "QUEUED":
        row.status = "CANCELLED"
        row.ended_at = datetime.now(UTC)
        row.error = "cancelled before start"
    row.cancel_requested = True
    row.version += 1
    row.updated_at = datetime.now(UTC)
    await ctx.session.flush()
    await audit.record(ctx, "agent_run.cancel", "agent_run", run_id, details={"status": row.status})
    return row


async def list_definitions(ctx: Ctx) -> list[AgentDefinition]:
    if not ctx.principal.has_anywhere("agent_run:read"):
        await audit.record_denial(ctx, "agent_run:read", "agent_definition", None)
        raise ForbiddenError("Missing permission agent_run:read")
    rows = await ctx.session.execute(
        select(AgentDefinition).order_by(AgentDefinition.agent_key, AgentDefinition.version)
    )
    return list(rows.scalars())
