"""Run creation and budgets, shared by the API (user runs) and the agent worker (incident runs)."""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.agents.definitions import AgentSpec
from factorypulse.core import telemetry
from factorypulse.core.ids import uuid7

DEFAULT_BUDGETS = {"runs_per_hour": 20, "tokens_per_day": 2_000_000}


async def org_budgets(session: AsyncSession, org_id: uuid.UUID) -> dict[str, int]:
    settings = (
        await session.execute(text("SELECT settings FROM organizations WHERE id = :o"), {"o": org_id})
    ).scalar() or {}
    budgets = {**DEFAULT_BUDGETS, **(settings.get("agent_budgets") or {})}
    return {k: int(v) for k, v in budgets.items()}


async def tokens_today(session: AsyncSession) -> int:
    used: int = (
        await session.execute(
            text("""SELECT coalesce(sum(prompt_tokens + completion_tokens), 0) FROM agent_runs
                    WHERE queued_at >= date_trunc('day', now())""")
        )
    ).scalar_one()
    return used


async def create_run(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    spec: AgentSpec,
    trigger: str,
    scope_path: str,
    idempotency_key: str,
    input: dict[str, Any],
    incident_id: uuid.UUID | None = None,
    initiated_by_user_id: uuid.UUID | None = None,
) -> tuple[uuid.UUID, str, bool]:
    """Insert a QUEUED run (or BUDGET_EXCEEDED when the org's hourly run budget is spent). Idempotent on
    ``idempotency_key``: a duplicate returns the existing run. Returns ``(run_id, status, created)``."""
    existing = (
        await session.execute(
            text("SELECT id, status FROM agent_runs WHERE idempotency_key = :k"), {"k": idempotency_key}
        )
    ).first()
    if existing is not None:
        return existing.id, existing.status, False
    budgets = await org_budgets(session, org_id)
    recent: int = (
        await session.execute(
            # One investigation counts once: specialist child runs are part of their orchestrator's run.
            text("""SELECT count(*) FROM agent_runs WHERE queued_at > now() - interval '1 hour'
                    AND status <> 'BUDGET_EXCEEDED' AND parent_run_id IS NULL""")
        )
    ).scalar_one()
    over = recent >= budgets["runs_per_hour"]
    run_id = uuid7()
    traceparent = telemetry.current_traceparent()
    row = (
        await session.execute(
            text("""
                INSERT INTO agent_runs (id, organization_id, agent_definition_id, agent_key, incident_id, trigger,
                    initiated_by_user_id, status, idempotency_key, input, scope_path, error, ended_at,
                    traceparent, trace_id)
                VALUES (:id, :org, :def, :key, :incident, :trigger, :user, :status, :idem, CAST(:input AS jsonb),
                    CAST(:path AS ltree), :error, CASE WHEN :over THEN now() END, :traceparent, :trace_id)
                ON CONFLICT (organization_id, idempotency_key) DO NOTHING
                RETURNING id, status
            """),
            {
                "id": run_id,
                "org": org_id,
                "def": spec.definition_id,
                "key": spec.agent_key,
                "incident": incident_id,
                "trigger": trigger,
                "user": initiated_by_user_id,
                "status": "BUDGET_EXCEEDED" if over else "QUEUED",
                "idem": idempotency_key,
                "input": json.dumps(input, default=str),
                "path": scope_path,
                "error": "The organization's hourly agent run budget is exhausted" if over else None,
                "over": over,
                # The claim loop executes the run later, in another task: it continues this trace from the row.
                "traceparent": traceparent,
                "trace_id": telemetry.trace_id_of(traceparent),
            },
        )
    ).first()
    if row is None:  # lost a race with an identical request
        again = (
            await session.execute(
                text("SELECT id, status FROM agent_runs WHERE idempotency_key = :k"), {"k": idempotency_key}
            )
        ).one()
        return again.id, again.status, False
    await session.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, actor_id, action, resource_type, resource_id,
                    outcome, details)
                VALUES (:org, :actor_type, :actor, 'agent_run.create', 'agent_run', :id, :outcome,
                    CAST(:details AS jsonb))"""),
        {
            "org": org_id,
            "actor_type": "USER" if initiated_by_user_id else "SYSTEM",
            "actor": initiated_by_user_id,
            "id": row.id,
            "outcome": "DENIED" if over else "SUCCESS",
            "details": json.dumps(
                {"agent_key": spec.agent_key, "trigger": trigger, "incident_id": incident_id, "status": row.status},
                default=str,
            ),
        },
    )
    return row.id, row.status, True
