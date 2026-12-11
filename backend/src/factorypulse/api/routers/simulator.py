"""Telemetry simulator control (M8, doc 05 §2.8). The API records runs; the ``simulator`` worker executes them."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, status
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep
from factorypulse.domain import simulator_control as svc
from factorypulse.domain.simulator_control import Scenario, SimulatorRunCreate, SimulatorRunOut

router = APIRouter(tags=["simulator"])
STATUS_PATTERN = r"^(QUEUED|RUNNING|STOPPING|COMPLETED|STOPPED|FAILED)$"


class SimulatorRunPage(BaseModel):
    items: list[SimulatorRunOut]
    next_cursor: str | None


@router.get("/simulator/scenarios", response_model=list[Scenario])
async def list_scenarios(ctx: CtxDep) -> Any:
    return await svc.list_scenarios(ctx)


@router.get("/simulator/runs", response_model=SimulatorRunPage)
async def list_runs(
    ctx: CtxDep,
    status_: Annotated[str | None, Query(alias="status", pattern=STATUS_PATTERN)] = None,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Any:
    page = await svc.list_runs(ctx, status_, cursor, limit)
    return SimulatorRunPage(items=page.items, next_cursor=page.next_cursor)


@router.post("/simulator/runs", response_model=SimulatorRunOut, status_code=status.HTTP_201_CREATED)
async def start_run(ctx: CtxDep, data: SimulatorRunCreate) -> Any:
    """Queue a real-time run. 409 while another run of the organization is queued or running."""
    return await svc.start_run(ctx, data)


@router.get("/simulator/runs/{run_id}", response_model=SimulatorRunOut)
async def get_run(ctx: CtxDep, run_id: uuid.UUID) -> Any:
    return await svc.get_run(ctx, run_id)


@router.post("/simulator/runs/{run_id}/stop", response_model=SimulatorRunOut)
async def stop_run(ctx: CtxDep, run_id: uuid.UUID) -> Any:
    """A queued run ends at once (STOPPED); a running one moves to STOPPING and its runner stops within seconds."""
    return await svc.stop_run(ctx, run_id)
