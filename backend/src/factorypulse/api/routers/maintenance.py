"""Maintenance API (doc 05 §2.5): work orders, their state machine, technicians, machine history."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.domain import maintenance as svc
from factorypulse.domain.approvals import ApprovalOut
from factorypulse.domain.maintenance import (
    TechnicianOut,
    TechnicianUpdate,
    TransitionIn,
    WorkOrderCreate,
    WorkOrderDetailOut,
    WorkOrderOut,
    WoStatus,
)

router = APIRouter(tags=["maintenance"])
Limit = Annotated[int, Query(ge=1, le=200)]


class WorkOrderPage(BaseModel):
    items: list[WorkOrderOut]
    next_cursor: str | None


@router.get("/work-orders", response_model=WorkOrderPage)
async def list_work_orders(
    ctx: CtxDep,
    status: WoStatus | None = None,
    machine_id: uuid.UUID | None = None,
    incident_id: uuid.UUID | None = None,
    open_only: bool = False,
    assigned_to_me: bool | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_work_orders(
        ctx,
        status=status,
        machine_id=machine_id,
        incident_id=incident_id,
        open_only=open_only,
        assigned_to_me=assigned_to_me,
        cursor=cursor,
        limit=limit,
    )


@router.get("/work-orders/{wo_id}", response_model=WorkOrderDetailOut)
async def get_work_order(ctx: CtxDep, wo_id: uuid.UUID, response: Response) -> Any:
    wo = await svc.get_work_order(ctx, wo_id)
    response.headers["ETag"] = f'"{wo.version}"'
    return wo


@router.post(
    "/work-orders",
    status_code=status.HTTP_201_CREATED,
    responses={201: {"model": WorkOrderDetailOut}, 202: {"model": ApprovalOut}},
)
async def create_work_order(ctx: CtxDep, data: WorkOrderCreate) -> Any:
    """Approvers create the work order directly (201). Other requesters get an approval request (202)."""
    kind, value = await svc.create_work_order(ctx, data)
    if kind == "work_order":
        return JSONResponse(
            jsonable_encoder(value),
            status_code=201,
            headers={"Location": f"/api/v1/work-orders/{value.id}", "ETag": f'"{value.version}"'},
        )
    return JSONResponse(
        jsonable_encoder(ApprovalOut.model_validate(value)),
        status_code=202,
        headers={"Location": f"/api/v1/approvals/{value.id}"},
    )


@router.post("/work-orders/{wo_id}/transition", response_model=WorkOrderDetailOut)
async def transition(ctx: CtxDep, wo_id: uuid.UUID, data: TransitionIn, version: IfMatch, response: Response) -> Any:
    wo = await svc.transition(ctx, wo_id, data, version)
    response.headers["ETag"] = f'"{wo.version}"'
    return wo


@router.get("/machines/{machine_id}/maintenance-history", response_model=list[WorkOrderOut])
async def maintenance_history(ctx: CtxDep, machine_id: uuid.UUID, limit: Limit = 50) -> Any:
    return await svc.maintenance_history(ctx, machine_id, limit)


@router.get("/technicians", response_model=list[TechnicianOut])
async def list_technicians(ctx: CtxDep, factory_id: uuid.UUID | None = None, available: bool | None = None) -> Any:
    return await svc.list_technicians(ctx, factory_id, available)


@router.patch("/technicians/{technician_id}", response_model=TechnicianOut)
async def update_technician(ctx: CtxDep, technician_id: uuid.UUID, data: TechnicianUpdate) -> Any:
    """Availability, shift, skills or name (M8). Audited with the before and after values."""
    return await svc.update_technician(ctx, technician_id, data)
