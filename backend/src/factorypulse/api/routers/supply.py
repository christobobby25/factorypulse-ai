"""Supply chain and inventory API (doc 05 §2.6)."""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel, Field

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.domain import approvals
from factorypulse.domain import supply as svc
from factorypulse.domain.approvals import AdjustmentPayload, ApprovalOut, PurchasePayload
from factorypulse.domain.supply import (
    AtRiskOut,
    InventoryItemOut,
    MovementOut,
    PurchaseOrderDetailOut,
    PurchaseOrderOut,
    SupplierCreate,
    SupplierOut,
    SupplierPerformanceOut,
    SupplierStatus,
    SupplierUpdate,
)

router = APIRouter(tags=["supply"])
Limit = Annotated[int, Query(ge=1, le=200)]
PoStatus = Literal[
    "DRAFT", "PENDING_APPROVAL", "APPROVED", "SENT", "PARTIALLY_RECEIVED", "RECEIVED", "CANCELLED", "DELAYED"
]


class SupplierPage(BaseModel):
    items: list[SupplierOut]
    next_cursor: str | None


class PurchaseOrderPage(BaseModel):
    items: list[PurchaseOrderOut]
    next_cursor: str | None


class InventoryPage(BaseModel):
    items: list[InventoryItemOut]
    next_cursor: str | None


class MovementPage(BaseModel):
    items: list[MovementOut]
    next_cursor: str | None


class PurchaseRequestIn(PurchasePayload):
    incident_id: uuid.UUID | None = Field(default=None, description="Incident that motivated the purchase")


class AdjustmentRequestIn(AdjustmentPayload):
    incident_id: uuid.UUID | None = None


def _etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


async def _request(ctx: Any, action_type: str, data: BaseModel, reason: str, incident_id: uuid.UUID | None) -> Any:
    return await approvals.create_request(
        ctx,
        action_type=action_type,
        payload=data.model_dump(mode="json", exclude={"incident_id"}, exclude_none=True),
        justification=reason,
        incident_id=incident_id,
    )


# ------------------------------------------------------------------ suppliers


@router.get("/suppliers", response_model=SupplierPage)
async def list_suppliers(
    ctx: CtxDep,
    status: SupplierStatus | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_suppliers(ctx, status=status, q=q, cursor=cursor, limit=limit)


@router.get("/suppliers/{supplier_id}", response_model=SupplierOut)
async def get_supplier(ctx: CtxDep, supplier_id: uuid.UUID, response: Response) -> Any:
    row = await svc.get_supplier(ctx, supplier_id)
    _etag(response, row.version)
    return row


@router.post("/suppliers", response_model=SupplierOut, status_code=status.HTTP_201_CREATED)
async def create_supplier(ctx: CtxDep, data: SupplierCreate, response: Response) -> Any:
    row = await svc.create_supplier(ctx, data)
    response.headers["Location"] = f"/api/v1/suppliers/{row.id}"
    _etag(response, row.version)
    return row


@router.patch("/suppliers/{supplier_id}", response_model=SupplierOut)
async def update_supplier(
    ctx: CtxDep, supplier_id: uuid.UUID, data: SupplierUpdate, version: IfMatch, response: Response
) -> Any:
    row = await svc.update_supplier(ctx, supplier_id, data, version)
    _etag(response, row.version)
    return row


@router.get("/suppliers/{supplier_id}/performance", response_model=SupplierPerformanceOut)
async def supplier_performance(ctx: CtxDep, supplier_id: uuid.UUID) -> Any:
    return await svc.supplier_performance(ctx, supplier_id)


# ------------------------------------------------------------------ purchasing


@router.get("/purchase-orders", response_model=PurchaseOrderPage)
async def list_purchase_orders(
    ctx: CtxDep,
    status: PoStatus | None = None,
    supplier_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    open_only: bool = False,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_purchase_orders(
        ctx,
        status=status,
        supplier_id=supplier_id,
        factory_id=factory_id,
        open_only=open_only,
        cursor=cursor,
        limit=limit,
    )


@router.get("/purchase-orders/{po_id}", response_model=PurchaseOrderDetailOut)
async def get_purchase_order(ctx: CtxDep, po_id: uuid.UUID) -> Any:
    return await svc.get_purchase_order(ctx, po_id)


@router.post("/purchase-requests", response_model=ApprovalOut, status_code=status.HTTP_201_CREATED)
async def request_purchase(ctx: CtxDep, data: PurchaseRequestIn, response: Response) -> Any:
    """Creates a PURCHASE_REQUEST approval; the purchase order is created when it executes."""
    row = await _request(ctx, "PURCHASE_REQUEST", data, data.reason, data.incident_id)
    response.headers["Location"] = f"/api/v1/approvals/{row.id}"
    _etag(response, row.version)
    return row


# ------------------------------------------------------------------ inventory


@router.get("/inventory", response_model=InventoryPage)
async def list_inventory(
    ctx: CtxDep,
    factory_id: uuid.UUID | None = None,
    item_type: Literal["RAW_MATERIAL", "COMPONENT", "FINISHED_GOOD", "SPARE_PART"] | None = None,
    below_reorder_point: bool = False,
    q: Annotated[str | None, Query(max_length=100)] = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_inventory(
        ctx,
        factory_id=factory_id,
        item_type=item_type,
        below_reorder_point=below_reorder_point,
        q=q,
        cursor=cursor,
        limit=limit,
    )


@router.get("/inventory/at-risk", response_model=list[AtRiskOut])
async def list_at_risk(
    ctx: CtxDep,
    factory_id: uuid.UUID | None = None,
    horizon_days: Annotated[int, Query(ge=1, le=90)] = 14,
) -> Any:
    return await svc.list_at_risk(ctx, factory_id=factory_id, horizon_days=horizon_days)


@router.get("/inventory/{item_id}", response_model=InventoryItemOut)
async def get_item(ctx: CtxDep, item_id: uuid.UUID) -> Any:
    return await svc.get_item(ctx, item_id)


@router.get("/inventory/{item_id}/movements", response_model=MovementPage)
async def list_movements(ctx: CtxDep, item_id: uuid.UUID, cursor: str | None = None, limit: Limit = 50) -> Any:
    return await svc.list_movements(ctx, item_id, cursor, limit)


@router.post("/inventory-adjustments", response_model=ApprovalOut, status_code=status.HTTP_201_CREATED)
async def request_adjustment(ctx: CtxDep, data: AdjustmentRequestIn, response: Response) -> Any:
    """Creates an INVENTORY_ADJUSTMENT approval; stock changes when it executes."""
    row = await _request(ctx, "INVENTORY_ADJUSTMENT", data, data.reason, data.incident_id)
    response.headers["Location"] = f"/api/v1/approvals/{row.id}"
    _etag(response, row.version)
    return row
