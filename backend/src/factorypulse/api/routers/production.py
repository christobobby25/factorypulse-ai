"""Production API (doc 05 §2.4): orders, batches, OEE metrics and schedule-change requests."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel, Field

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.domain import approvals
from factorypulse.domain import production as svc
from factorypulse.domain.approvals import ApprovalOut, SchedulePayload
from factorypulse.domain.production import (
    BatchOut,
    MetricOut,
    MetricSummaryOut,
    OrderStatus,
    ProductionOrderCreate,
    ProductionOrderOut,
    ProductionOrderUpdate,
)

router = APIRouter(tags=["production"])
Limit = Annotated[int, Query(ge=1, le=200)]


class ProductionOrderPage(BaseModel):
    items: list[ProductionOrderOut]
    next_cursor: str | None


class ScheduleChangeIn(SchedulePayload):
    incident_id: uuid.UUID | None = Field(default=None, description="Incident that motivated the change")


def _etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


@router.get("/production-orders", response_model=ProductionOrderPage)
async def list_orders(
    ctx: CtxDep,
    line_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    status: OrderStatus | None = None,
    open_only: bool = False,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_orders(
        ctx,
        line_id=line_id,
        factory_id=factory_id,
        status=status,
        open_only=open_only,
        cursor=cursor,
        limit=limit,
    )


@router.get("/production-orders/{order_id}", response_model=ProductionOrderOut)
async def get_order(ctx: CtxDep, order_id: uuid.UUID, response: Response) -> Any:
    row = await svc.get_order(ctx, order_id)
    _etag(response, row.version)
    return row


@router.post("/production-orders", response_model=ProductionOrderOut, status_code=status.HTTP_201_CREATED)
async def create_order(ctx: CtxDep, data: ProductionOrderCreate, response: Response) -> Any:
    row = await svc.create_order(ctx, data)
    response.headers["Location"] = f"/api/v1/production-orders/{row.id}"
    _etag(response, row.version)
    return row


@router.patch("/production-orders/{order_id}", response_model=ProductionOrderOut)
async def update_order(
    ctx: CtxDep, order_id: uuid.UUID, data: ProductionOrderUpdate, version: IfMatch, response: Response
) -> Any:
    row = await svc.update_order(ctx, order_id, data, version)
    _etag(response, row.version)
    return row


@router.get("/production-orders/{order_id}/batches", response_model=list[BatchOut])
async def list_batches(ctx: CtxDep, order_id: uuid.UUID) -> Any:
    return await svc.list_batches(ctx, order_id)


@router.get("/batches/{batch_id}", response_model=BatchOut)
async def get_batch(ctx: CtxDep, batch_id: uuid.UUID) -> Any:
    return await svc.get_batch(ctx, batch_id)


@router.get("/production-metrics", response_model=list[MetricOut])
async def list_metrics(
    ctx: CtxDep,
    line_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    granularity: Literal["HOUR", "SHIFT", "DAY"] = "HOUR",
) -> Any:
    return await svc.list_metrics(
        ctx, line_id=line_id, factory_id=factory_id, start=start, end=end, granularity=granularity
    )


@router.get("/production-metrics/summary", response_model=list[MetricSummaryOut])
async def metrics_summary(
    ctx: CtxDep,
    group_by: Literal["factory", "line"] = "factory",
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
) -> Any:
    return await svc.metrics_summary(ctx, group_by=group_by, start=start, end=end)


@router.post("/schedule-changes", response_model=ApprovalOut, status_code=status.HTTP_201_CREATED)
async def request_schedule_change(ctx: CtxDep, data: ScheduleChangeIn, response: Response) -> Any:
    """Schedule changes always go through an approval request; the order changes when it executes."""
    row = await approvals.create_request(
        ctx,
        action_type="SCHEDULE_CHANGE",
        payload=data.model_dump(mode="json", exclude={"incident_id"}, exclude_none=True),
        justification=data.reason,
        incident_id=data.incident_id,
    )
    response.headers["Location"] = f"/api/v1/approvals/{row.id}"
    _etag(response, row.version)
    return row
