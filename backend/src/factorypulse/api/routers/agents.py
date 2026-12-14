"""Agents API (doc 05 §2.7): start, follow and cancel agent runs; list definitions."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Header, Query, Response, status
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep
from factorypulse.domain import agent_runs as svc
from factorypulse.domain import agent_usage as usage_svc
from factorypulse.domain.agent_runs import (
    AgentDefinitionOut,
    AgentRunCreate,
    AgentRunDetailOut,
    AgentRunOut,
    AgentStepOut,
)
from factorypulse.domain.agent_usage import AgentUsage

router = APIRouter(tags=["agents"])
Limit = Annotated[int, Query(ge=1, le=200)]


class AgentRunPage(BaseModel):
    items: list[AgentRunOut]
    next_cursor: str | None


@router.post("/agent-runs", response_model=AgentRunOut, status_code=status.HTTP_202_ACCEPTED)
async def start_run(
    ctx: CtxDep,
    data: AgentRunCreate,
    response: Response,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key", max_length=200)] = None,
) -> Any:
    run = await svc.start_run(ctx, data, idempotency_key)
    response.headers["Location"] = f"/api/v1/agent-runs/{run.id}"
    return run


@router.post("/incidents/{incident_id}/investigate", response_model=AgentRunOut, status_code=status.HTTP_202_ACCEPTED)
async def investigate_incident(ctx: CtxDep, incident_id: uuid.UUID, response: Response) -> Any:
    run = await svc.investigate_incident(ctx, incident_id)
    response.headers["Location"] = f"/api/v1/agent-runs/{run.id}"
    return run


@router.get("/agent-runs/usage", response_model=AgentUsage)
async def agent_usage(ctx: CtxDep, days: Annotated[int, Query(ge=1, le=90)] = 7) -> Any:
    """Tokens, cost and runs over the last ``days`` (by day, agent and model), and the organization's budgets."""
    return await usage_svc.usage(ctx, days)


@router.get("/agent-runs", response_model=AgentRunPage)
async def list_runs(
    ctx: CtxDep,
    incident_id: uuid.UUID | None = None,
    status: str | None = Query(
        default=None, pattern="^(QUEUED|RUNNING|SUCCEEDED|FAILED|TIMED_OUT|CANCELLED|BUDGET_EXCEEDED)$"
    ),
    agent_key: str | None = Query(default=None, max_length=40),
    mine: bool = False,
    include_children: Annotated[
        bool, Query(description="Also list specialist child runs (always included when filtering by agent_key)")
    ] = False,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_runs(
        ctx,
        incident_id=incident_id,
        status=status,
        agent_key=agent_key,
        mine=mine,
        cursor=cursor,
        limit=limit,
        include_children=include_children,
    )


@router.get("/agent-runs/{run_id}", response_model=AgentRunDetailOut)
async def get_run(ctx: CtxDep, run_id: uuid.UUID, response: Response) -> Any:
    run = await svc.get_run(ctx, run_id)
    response.headers["ETag"] = f'"{run.version}"'
    return run


@router.get("/agent-runs/{run_id}/steps", response_model=list[AgentStepOut])
async def list_steps(ctx: CtxDep, run_id: uuid.UUID) -> Any:
    return await svc.list_steps(ctx, run_id)


@router.post("/agent-runs/{run_id}/cancel", response_model=AgentRunOut)
async def cancel_run(ctx: CtxDep, run_id: uuid.UUID) -> Any:
    return await svc.cancel_run(ctx, run_id)


@router.get("/agent-definitions", response_model=list[AgentDefinitionOut])
async def list_definitions(ctx: CtxDep) -> Any:
    return await svc.list_definitions(ctx)
