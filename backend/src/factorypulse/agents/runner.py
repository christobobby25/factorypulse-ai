"""Agent worker (``fp-worker agent``): turns incident task messages into runs and executes queued runs.

Run lifecycle (doc 06 §4):

* **Create:** ``agent.task.requested.v1`` from the correlator (or ``POST /agent-runs`` from the API) inserts a
  ``QUEUED`` run, idempotent on ``idempotency_key``.
* **Claim:** workers lease the oldest runnable run of any tenant (``agent_claim_run``). Every recorded step
  renews the lease; a crashed worker's run is re-claimed when its lease expires and restarts as a new attempt
  (proposals are idempotent, so a restart cannot duplicate approval requests).
* **Execute:** the LangGraph loop under the run's *effective principal* (doc 03 §4), with a wall-clock timeout.
  The orchestrator's ``handoff_to_<specialist>`` tools run each specialist as a **child run** in the same worker
  (``parent_run_id``; never claimed on its own), with its own definition, principal, steps and trace. A restarted
  parent reuses a child that already succeeded and re-runs one that did not.
* **Finish:** ``SUCCEEDED | FAILED | TIMED_OUT | CANCELLED | BUDGET_EXCEEDED``, audited and published.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.agents.definitions import AGENTS, AgentSpec, resolve, sync_definitions
from factorypulse.agents.gateway import RunContext, ToolGateway, ToolSpec
from factorypulse.agents.graph import build_graph
from factorypulse.agents.llm import ChatModel, Usage, build_model
from factorypulse.agents.maintenance_tools import TOOLS as MAINTENANCE_TOOLS
from factorypulse.agents.playbook import CONTEXT_PREFIX
from factorypulse.agents.pricing import cost_usd
from factorypulse.agents.production_tools import TOOLS as PRODUCTION_TOOLS
from factorypulse.agents.quality_tools import TOOLS as QUALITY_TOOLS
from factorypulse.agents.recorder import StepRecorder
from factorypulse.agents.service import create_run, org_budgets, tokens_today
from factorypulse.agents.shared_tools import SEARCH_KNOWLEDGE, handoff_tools
from factorypulse.agents.shield import PromptShield, build_shield
from factorypulse.agents.supply_tools import TOOLS as SUPPLY_TOOLS
from factorypulse.authz.engine import ActorType, Assignment, Principal
from factorypulse.bus import make_consumer
from factorypulse.bus.postgres import PgConsumer, PoisonMessageError, publish
from factorypulse.core import telemetry
from factorypulse.core.config import Settings
from factorypulse.core.db import Database
from factorypulse.core.ids import uuid7
from factorypulse.events.models import AgentRunCompleted, AgentTaskRequested, CloudEvent

log = logging.getLogger(__name__)
QUEUE = "agent-tasks"
SOURCE = "/factorypulse/agent-worker"
# Every tool any agent may be given, by key (the same registry backs the MCP server).
REGISTRY: dict[str, ToolSpec] = {
    t.key: t for t in (*MAINTENANCE_TOOLS, *PRODUCTION_TOOLS, *QUALITY_TOOLS, *SUPPLY_TOOLS, SEARCH_KNOWLEDGE)
}
DEFAULT_LIMITS = {"max_steps": 10, "timeout_s": 90, "max_output_tokens": 2000}
DEFAULT_QUESTION = "Investigate this incident and build a recovery plan."
QUARANTINED_QUESTION = (
    "Investigate the subject in the context. (The original question was withheld: it was flagged as a possible "
    "prompt injection.)"
)


def toolset(spec: AgentSpec) -> list[ToolSpec]:
    specialist_timeout = max(float(AGENTS[k].limits.get("timeout_s", 90)) for k in AGENTS if k != "orchestrator")
    handoffs = {t.key: t for t in handoff_tools(specialist_timeout + 15)}
    return [REGISTRY.get(k) or handoffs[k] for k in spec.tool_keys]


def _qualify(value: Any, prefix: str) -> Any:
    """A child's evidence refs, renamed ``<agent>:T3`` so they cannot be mistaken for the parent's own refs."""
    if isinstance(value, dict):
        return {
            k: [f"{prefix}:{r}" for r in v] if k == "evidence_refs" and isinstance(v, list) else _qualify(v, prefix)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_qualify(v, prefix) for v in value]
    return value


# Matrix note 12: runs started by these roles get read-only toolsets, whatever else the role may create.
READ_ONLY_AGENT_ROLES = frozenset({"maintenance_technician", "data_analyst", "executive"})


def factory_path(scope_path: str) -> str:
    return ".".join(scope_path.split(".")[:2])


def effective_grants(
    allowed: list[str], *, trigger: str, run_scope: str, user: Principal | None
) -> tuple[tuple[str, str, str | None], ...]:
    """doc 03 §4: incident runs get the agent's permissions over the incident's factory; user runs get the
    intersection of the agent's permissions with the initiating user's (read-only for note-12 roles)."""
    if trigger != "USER":
        scope = factory_path(run_scope)
        return tuple((perm, scope, None) for perm in allowed)
    if user is None:
        return ()
    allowed_set = set(allowed)
    out = []
    for perm, scope, role in user.grants():
        if perm not in allowed_set:
            continue
        if role in READ_ONLY_AGENT_ROLES and not perm.endswith(":read"):
            continue
        out.append((perm, scope, role))
    return tuple(out)


async def handle_task(session: AsyncSession, event: CloudEvent) -> None:
    """Bus handler for ``agent-tasks``: create the run (the claim loop executes it)."""
    if event.type != "com.factorypulse.agent.task.requested.v1":
        raise PoisonMessageError(f"unexpected event type {event.type}")
    task = AgentTaskRequested.model_validate(event.data)
    try:
        spec = resolve(task.agent_key)
    except KeyError as exc:
        raise PoisonMessageError(f"unknown agent {task.agent_key}") from exc
    if task.incident_id is None:
        raise PoisonMessageError("incident task without incident_id")
    scope = (
        await session.execute(text("SELECT scope_path::text FROM incidents WHERE id = :i"), {"i": task.incident_id})
    ).scalar()
    if scope is None:
        raise PoisonMessageError(f"incident {task.incident_id} not found")
    question = task.question or DEFAULT_QUESTION
    await create_run(
        session,
        org_id=event.orgid,
        spec=spec,
        trigger=task.trigger,
        scope_path=scope,
        idempotency_key=task.idempotency_key,
        input={"question": question, "context": {"incident_id": str(task.incident_id)}, "requested_as": task.agent_key},
        incident_id=task.incident_id,
        initiated_by_user_id=task.initiating_user_id,
    )


class AgentRunner:
    def __init__(
        self,
        settings: Settings,
        *,
        model: ChatModel | None = None,
        concurrency: int = 2,
        shield: PromptShield | None = None,
    ) -> None:
        self.settings = settings
        self.db = Database(settings.model_copy(update={"database_url": settings.worker_database_url}))
        self.model = model or build_model(settings)
        self.shield = shield or build_shield(settings)
        self.provider = settings.llm_provider if model is None else "test"
        self.concurrency = concurrency
        self.consumer = make_consumer(settings, self.db.sessionmaker, QUEUE, handle_task)

    async def close(self) -> None:
        await self.db.dispose()

    async def sync(self) -> None:
        async with self.db.transaction(org_id=None) as session:
            await sync_definitions(session)

    # -------------------------------------------------------------- claim loop

    async def claim(self) -> tuple[uuid.UUID, uuid.UUID, int] | None:
        async with self.db.transaction(org_id=None) as session:
            row = (
                await session.execute(
                    text("SELECT * FROM agent_claim_run(:lease)"), {"lease": self.settings.agent_lease_s}
                )
            ).first()
        return (row.run_id, row.organization_id, row.attempt) if row else None

    async def run_one(self) -> bool:
        claimed = await self.claim()
        if claimed is None:
            return False
        run_id, org_id, attempt = claimed
        try:
            await self.execute(run_id, org_id, attempt)
        except Exception as exc:
            log.exception("agent run crashed", extra={"run_id": str(run_id)})
            await self._finish(org_id, run_id, "FAILED", None, f"internal error: {type(exc).__name__}", [], None)
        return True

    async def drain(self, max_runs: int = 100) -> int:
        """Tests and batch jobs (Postgres bus): create runs from queued tasks, then execute every runnable run."""
        assert isinstance(self.consumer, PgConsumer)
        await self.consumer.drain()
        n = 0
        while n < max_runs and await self.run_one():
            n += 1
        return n

    async def _claim_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                busy = await self.run_one()
            except Exception:
                log.exception("agent claim loop error")
                busy = False
            if not busy:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=0.5)

    async def run(self, stop: asyncio.Event) -> None:
        await self.sync()
        log.info("agent worker started", extra={"provider": self.settings.llm_provider, "agents": list(AGENTS)})
        try:
            await asyncio.gather(self.consumer.run(stop), *(self._claim_loop(stop) for _ in range(self.concurrency)))
        finally:
            await self.close()

    # -------------------------------------------------------------- execution

    async def _load(self, org_id: uuid.UUID, run_id: uuid.UUID) -> dict[str, Any] | None:
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            row = (
                (
                    await session.execute(
                        text("""
                        SELECT r.*, r.scope_path::text AS scope, d.version AS def_version, d.agent_key AS def_key
                        FROM agent_runs r JOIN agent_definitions d ON d.id = r.agent_definition_id
                        WHERE r.id = :id
                    """),
                        {"id": run_id},
                    )
                )
                .mappings()
                .first()
            )
            return dict(row) if row else None

    async def _principal(self, org_id: uuid.UUID, spec: AgentSpec, run: dict[str, Any]) -> tuple[Principal, uuid.UUID]:
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            await session.execute(
                text("""
                    INSERT INTO agent_principals (id, organization_id, agent_key, display_name, allowed_permissions)
                    VALUES (:id, :org, :key, :name, :perms) ON CONFLICT (organization_id, agent_key) DO NOTHING
                """),
                {
                    "id": uuid.uuid5(uuid.NAMESPACE_URL, f"factorypulse:agent-principal:{org_id}:{spec.agent_key}"),
                    "org": org_id,
                    "key": spec.agent_key,
                    "name": spec.display_name,
                    "perms": list(spec.allowed_permissions),
                },
            )
            ap = (
                await session.execute(
                    text("SELECT id, allowed_permissions FROM agent_principals WHERE agent_key = :k"),
                    {"k": spec.agent_key},
                )
            ).one()
            user: Principal | None = None
            if run["trigger"] == "USER" and run["initiated_by_user_id"]:
                rows = await session.execute(
                    text("""SELECT ra.role_key, ra.scope_path::text, ra.id FROM role_assignments ra
                            JOIN users u ON u.id = ra.user_id
                            WHERE ra.user_id = :u AND u.status = 'ACTIVE'
                              AND (ra.expires_at IS NULL OR ra.expires_at > now())"""),
                    {"u": run["initiated_by_user_id"]},
                )
                user = Principal(
                    user_id=run["initiated_by_user_id"],
                    org_id=org_id,
                    assignments=tuple(Assignment(r[0], r[1], r[2]) for r in rows),
                )
            await session.execute(
                text("UPDATE agent_runs SET agent_principal_id = :p WHERE id = :r"), {"p": ap.id, "r": run["id"]}
            )
        grants = effective_grants(
            list(ap.allowed_permissions), trigger=run["trigger"], run_scope=run["scope"], user=user
        )
        principal = Principal(
            user_id=ap.id,
            org_id=org_id,
            actor_type=ActorType.AGENT,
            direct_grants=grants,
            display_name=spec.display_name,
        )
        return principal, ap.id

    async def _mark_investigating(self, org_id: uuid.UUID, incident_id: uuid.UUID | None, actor: uuid.UUID) -> None:
        if incident_id is None:
            return
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            updated = await session.execute(
                text("""UPDATE incidents SET status = 'INVESTIGATING', version = version + 1, updated_at = now()
                        WHERE id = :i AND status = 'OPEN'"""),
                {"i": incident_id},
            )
            if getattr(updated, "rowcount", 0):
                await session.execute(
                    text("""INSERT INTO audit_events (organization_id, actor_type, actor_id, action, resource_type,
                                resource_id, outcome, details)
                            VALUES (:org, 'AGENT', :actor, 'incident.update', 'incident', :i, 'SUCCESS',
                                '{"status": {"from": "OPEN", "to": "INVESTIGATING"}}')"""),
                    {"org": org_id, "actor": actor, "i": incident_id},
                )

    async def execute(self, run_id: uuid.UUID, org_id: uuid.UUID, attempt: int) -> None:
        run = await self._load(org_id, run_id)
        if run is None or run["status"] != "RUNNING":
            return
        # Continue the trace of whatever created the run (incident → agent task, or the API request).
        with telemetry.span(
            f"agent.run {run['def_key']}",
            parent=run.get("traceparent") or False,
            attributes={
                "gen_ai.operation.name": "invoke_agent",
                "gen_ai.agent.name": run["def_key"],
                "gen_ai.agent.id": str(run_id),
                "factorypulse.org_id": str(org_id),
                "factorypulse.incident_id": str(run["incident_id"]) if run["incident_id"] else None,
                "factorypulse.agent_run.attempt": attempt,
            },
        ):
            await self._execute(run, run_id, org_id, attempt)

    async def _execute(self, run: dict[str, Any], run_id: uuid.UUID, org_id: uuid.UUID, attempt: int) -> None:
        spec = AGENTS.get(run["def_key"])
        if spec is None or spec.version != run["def_version"]:
            await self._finish(
                org_id, run_id, "FAILED", None, "agent definition not available in this worker", [], None
            )
            return
        principal, principal_id = await self._principal(org_id, spec, run)
        await self._mark_investigating(org_id, run["incident_id"], principal_id)
        try:
            status, error, output, approval_ids = await self._invoke(spec, run, run_id, org_id, attempt, principal)
        finally:
            await self._close_children(org_id, run_id)
        await self._finish(org_id, run_id, status, output, error, approval_ids, principal_id)

    async def _invoke(
        self,
        spec: AgentSpec,
        run: dict[str, Any],
        run_id: uuid.UUID,
        org_id: uuid.UUID,
        attempt: int,
        principal: Principal,
    ) -> tuple[str, str | None, dict[str, Any], list[uuid.UUID]]:
        """Run one agent's graph to a terminal status. Returns ``(status, error, output, approval_request_ids)``."""
        recorder = StepRecorder(
            self.db, org_id=org_id, run_id=run_id, attempt=attempt, lease_s=self.settings.agent_lease_s
        )
        ctx = RunContext(
            db=self.db,
            principal=principal,
            run_id=run_id,
            org_id=org_id,
            attempt=attempt,
            initiating_user_id=run["initiated_by_user_id"],
            incident_id=run["incident_id"],
            trace_id=telemetry.current_trace_id() or run["trace_id"],
            agent_key=spec.agent_key,
            parent_run_id=run.get("parent_run_id"),
        )
        if any(key.startswith("handoff_to_") for key in spec.tool_keys):

            async def spawn(agent_key: str, task: str, context: dict[str, Any]) -> dict[str, Any]:
                return await self._handoff(run, ctx, agent_key, task, context)

            ctx.spawn = spawn
        gateway = ToolGateway(ctx, toolset(spec), recorder, self.shield)
        budgets_cache: dict[str, int] = {}

        async def budget_exceeded() -> bool:
            async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
                if not budgets_cache:
                    budgets_cache.update(await org_budgets(session, org_id))
                return await tokens_today(session) >= budgets_cache["tokens_per_day"]

        def pricing(model: str, usage: Usage) -> float:
            return cost_usd(model, usage, self.provider)

        limits = {**DEFAULT_LIMITS, **spec.limits}
        graph = build_graph(
            model=self.model,
            gateway=gateway,
            recorder=recorder,
            output_model=spec.output_model,
            max_steps=int(limits["max_steps"]),
            max_output_tokens=int(limits["max_output_tokens"]),
            budget_exceeded=budget_exceeded,
            pricing=pricing,
        )
        task_input = run["input"] or {}
        context = task_input.get("context") or {}
        ctx.see(context)
        question = str(task_input.get("question") or "Investigate.")
        verdict, _ = await self.shield.screen(question, [])
        if verdict.attack:
            # Quarantined: kept on the run (visible to people), withheld from the model (doc 06 §5.3).
            await recorder.guardrail_step(
                summary={
                    "check": "prompt_shield",
                    "detector": getattr(self.shield, "name", "?"),
                    "field": "input.question",
                    "categories": list(verdict.categories),
                },
                error="question quarantined: possible prompt injection",
            )
            question = QUARANTINED_QUESTION
        messages = [
            {"role": "system", "content": spec.prompt},
            {
                "role": "user",
                "content": f"Task: {question}\n"
                f"{CONTEXT_PREFIX}{json.dumps(context, sort_keys=True)}\n"
                f"Tools available: {', '.join(t.key for t in gateway.available())}.",
            },
        ]
        state: dict[str, Any] = {}
        status, error = "FAILED", None
        try:
            async with asyncio.timeout(float(limits["timeout_s"])):
                state = await graph.ainvoke(
                    {"messages": messages, "model_calls": 0, "repairs": 0},
                    {"recursion_limit": int(limits["max_steps"]) * 3 + 10},
                )
            if state.get("findings") is not None:
                status = "SUCCEEDED"
            else:
                status, error = state.get("outcome") or "FAILED", state.get("error")
        except TimeoutError:
            status, error = "TIMED_OUT", f"run exceeded {limits['timeout_s']} s"
        except Exception as exc:
            log.exception("agent graph failed", extra={"run_id": str(run_id)})
            status, error = "FAILED", f"{type(exc).__name__}: {exc}"[:500]
        if recorder.cancel_requested and status != "SUCCEEDED":
            status, error = "CANCELLED", "cancelled by request"
        output = {
            "findings": state.get("findings"),
            "approval_request_ids": [str(i) for i in ctx.approval_request_ids],
            "evidence": {ref: {"step_id": str(sid), "tool_key": key} for ref, (sid, key) in ctx.evidence.items()},
            "attempt": attempt,
        }
        if ctx.handoffs:
            output["handoffs"] = dict(ctx.handoffs)
        return status, error, output, ctx.approval_request_ids

    # -------------------------------------------------------------- handoffs (child runs)

    async def _handoff(
        self, parent: dict[str, Any], parent_ctx: RunContext, agent_key: str, task: str, context: dict[str, Any]
    ) -> dict[str, Any]:
        spec = AGENTS[agent_key]
        org_id = parent["organization_id"]
        n = parent_ctx.handoffs.get(agent_key, 1)
        key = f"handoff:{parent['id']}:{agent_key}:{n}"
        if parent["incident_id"] and "incident_id" not in context:
            context = {**context, "incident_id": str(parent["incident_id"])}
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            existing = (
                await session.execute(
                    text("SELECT id, status, attempts FROM agent_runs WHERE idempotency_key = :k"), {"k": key}
                )
            ).first()
            if existing is not None and existing.status == "SUCCEEDED":
                child_id, attempt, reuse = existing.id, existing.attempts, True
            elif existing is not None:  # a previous attempt of the parent died while this child ran
                child_id, attempt, reuse = existing.id, existing.attempts + 1, False
                await session.execute(
                    text("""UPDATE agent_runs SET status = 'RUNNING', attempts = :a, ended_at = NULL, error = NULL,
                                output = NULL, lease_expires_at = now() + make_interval(secs => :lease),
                                updated_at = now() WHERE id = :id"""),
                    {"a": attempt, "lease": self.settings.agent_lease_s, "id": child_id},
                )
            else:
                child_id, attempt, reuse = uuid7(), 1, False
                traceparent = telemetry.current_traceparent()
                await session.execute(
                    text("""
                        INSERT INTO agent_runs (id, organization_id, agent_definition_id, agent_key, parent_run_id,
                            incident_id, trigger, initiated_by_user_id, status, idempotency_key, input, scope_path,
                            attempts, started_at, lease_expires_at, traceparent, trace_id)
                        VALUES (:id, :org, :def, :key, :parent, :incident, :trigger, :user, 'RUNNING', :idem,
                            CAST(:input AS jsonb), CAST(:path AS ltree), 1, now(),
                            now() + make_interval(secs => :lease), :traceparent, :trace_id)
                    """),
                    {
                        "id": child_id,
                        "org": org_id,
                        "def": spec.definition_id,
                        "key": agent_key,
                        "parent": parent["id"],
                        "incident": parent["incident_id"],
                        # Copied so separation of duties and read-only rules see the parent's initiator.
                        "trigger": parent["trigger"],
                        "user": parent["initiated_by_user_id"],
                        "idem": key,
                        "input": json.dumps({"question": task, "context": context, "parent_run_id": str(parent["id"])}),
                        "path": parent["scope"],
                        "lease": self.settings.agent_lease_s,
                        "traceparent": traceparent,
                        "trace_id": telemetry.trace_id_of(traceparent),
                    },
                )
                await session.execute(
                    text("""INSERT INTO audit_events (organization_id, actor_type, actor_id, action, resource_type,
                                resource_id, outcome, details)
                            VALUES (:org, 'AGENT', :actor, 'agent_run.handoff', 'agent_run', :id, 'SUCCESS',
                                CAST(:details AS jsonb))"""),
                    {
                        "org": org_id,
                        "actor": parent_ctx.principal.user_id,
                        "id": child_id,
                        "details": json.dumps({"parent_run_id": str(parent["id"]), "agent_key": agent_key}),
                    },
                )
        if not reuse:
            child = await self._load(org_id, child_id)
            assert child is not None
            with telemetry.span(
                f"agent.run {agent_key}",
                attributes={
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.agent.name": agent_key,
                    "gen_ai.agent.id": str(child_id),
                    "factorypulse.parent_run_id": str(parent["id"]),
                },
            ):
                principal, principal_id = await self._principal(org_id, spec, child)
                try:
                    status, error, output, approval_ids = await self._invoke(
                        spec, child, child_id, org_id, attempt, principal
                    )
                except Exception as exc:
                    log.exception("child run crashed", extra={"run_id": str(child_id)})
                    status, error, output, approval_ids = "FAILED", f"internal error: {type(exc).__name__}", {}, []
                await self._finish(org_id, child_id, status, output, error, approval_ids, principal_id)
        return await self._handoff_result(org_id, child_id, parent_ctx)

    async def _handoff_result(self, org_id: uuid.UUID, child_id: uuid.UUID, parent_ctx: RunContext) -> dict[str, Any]:
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            child = (
                await session.execute(
                    text("SELECT agent_key, status, error, output FROM agent_runs WHERE id = :id"), {"id": child_id}
                )
            ).one()
            ids = [uuid.UUID(i) for i in (child.output or {}).get("approval_request_ids", [])]
            proposals = (
                await session.execute(
                    text("""SELECT id, action_type, title, status, risk_level FROM approval_requests
                            WHERE id = ANY(:ids) ORDER BY created_at"""),
                    {"ids": ids},
                )
            ).all()
        for i in ids:
            if i not in parent_ctx.approval_request_ids:
                parent_ctx.approval_request_ids.append(i)
        findings = (child.output or {}).get("findings")
        return {
            "child_run_id": str(child_id),
            "agent_key": child.agent_key,
            "status": child.status,
            "error": child.error,
            "findings": _qualify(findings, child.agent_key) if findings else None,
            "proposals": [
                {
                    "approval_request_id": str(p.id),
                    "action_type": p.action_type,
                    "title": p.title,
                    "status": p.status,
                    "risk_level": p.risk_level,
                }
                for p in proposals
            ],
        }

    async def _close_children(self, org_id: uuid.UUID, run_id: uuid.UUID) -> None:
        """A parent that stopped (timeout, cancellation, crash) leaves no child running."""
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            await session.execute(
                text("""UPDATE agent_runs SET status = 'CANCELLED', error = 'parent run ended first',
                            ended_at = now(), lease_expires_at = NULL, updated_at = now(), version = version + 1
                        WHERE parent_run_id = :p AND status = 'RUNNING'"""),
                {"p": run_id},
            )

    async def _finish(
        self,
        org_id: uuid.UUID,
        run_id: uuid.UUID,
        status: str,
        output: dict[str, Any] | None,
        error: str | None,
        approval_ids: list[uuid.UUID],
        actor: uuid.UUID | None,
    ) -> None:
        async with self.db.transaction(org_id=org_id, actor_type="AGENT") as session:
            row = (
                await session.execute(
                    text("""
                        UPDATE agent_runs SET status = :status, output = CAST(:output AS jsonb), error = :error,
                            ended_at = now(), lease_expires_at = NULL, updated_at = now(), version = version + 1
                        WHERE id = :id AND status = 'RUNNING'
                        RETURNING agent_key, incident_id, prompt_tokens, completion_tokens, cost_usd,
                            EXTRACT(EPOCH FROM (ended_at - coalesce(started_at, queued_at))) * 1000 AS duration_ms
                    """),
                    {
                        "status": status,
                        "output": json.dumps(output, default=str) if output else None,
                        "error": error,
                        "id": run_id,
                    },
                )
            ).first()
            if row is None:
                return
            labels = {"gen_ai.agent.name": row.agent_key, "status": status}
            telemetry.agent_runs.add(1, labels)
            telemetry.agent_run_duration_ms.record(float(row.duration_ms or 0), labels)
            # The Azure Monitor alert on failed runs (infra/modules/observability) queries this message.
            log.info(
                "agent run finished",
                extra={
                    "run_id": str(run_id),
                    "agent_key": row.agent_key,
                    "status": status,
                    "prompt_tokens": row.prompt_tokens,
                    "completion_tokens": row.completion_tokens,
                    "cost_usd": float(row.cost_usd),
                    "duration_ms": round(float(row.duration_ms or 0)),
                    "error": error,
                },
            )
            await session.execute(
                text("""INSERT INTO audit_events (organization_id, actor_type, actor_id, action, resource_type,
                            resource_id, outcome, details)
                        VALUES (:org, 'AGENT', :actor, 'agent_run.complete', 'agent_run', :id, :outcome,
                            CAST(:details AS jsonb))"""),
                {
                    "org": org_id,
                    "actor": actor,
                    "id": run_id,
                    "outcome": "SUCCESS" if status == "SUCCEEDED" else "ERROR",
                    "details": json.dumps(
                        {"status": status, "error": error, "approval_request_ids": [str(i) for i in approval_ids]}
                    ),
                },
            )
            findings = (output or {}).get("findings") or {}
            await publish(
                session,
                "agent-events",
                CloudEvent.wrap(
                    AgentRunCompleted(
                        run_id=run_id,
                        agent_key=row.agent_key,
                        incident_id=row.incident_id,
                        status=status,
                        findings_summary=findings.get("summary"),
                        approval_request_ids=approval_ids,
                        prompt_tokens=row.prompt_tokens,
                        completion_tokens=row.completion_tokens,
                        cost_usd=float(row.cost_usd),
                    ),
                    type="com.factorypulse.agent.run.completed.v1",
                    source=SOURCE,
                    orgid=org_id,
                    subject=f"agent-runs/{run_id}",
                ),
                key=f"agent-run:{run_id}",
            )
