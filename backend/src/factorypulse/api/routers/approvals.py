"""Approvals API (doc 05 §2.7). Decisions need ``If-Match`` and ``Idempotency-Key``."""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Header, Query, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.core.errors import ValidationProblem
from factorypulse.domain import approvals as svc
from factorypulse.domain import idempotency
from factorypulse.domain.approvals import ApprovalCreate, ApprovalDetailOut, ApprovalOut, DecisionIn

router = APIRouter(tags=["approvals"])
Limit = Annotated[int, Query(ge=1, le=200)]
Status = Literal["PENDING", "APPROVED", "REJECTED", "EXPIRED", "EXECUTED", "EXECUTION_FAILED", "CANCELLED"]
ActionType = Literal[
    "MAINTENANCE_WORK_ORDER", "MACHINE_SHUTDOWN", "SCHEDULE_CHANGE", "PURCHASE_REQUEST", "INVENTORY_ADJUSTMENT"
]


class ApprovalPage(BaseModel):
    items: list[ApprovalOut]
    next_cursor: str | None


def _etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


@router.get("/approvals", response_model=ApprovalPage)
async def list_approvals(
    ctx: CtxDep,
    status: Status | None = None,
    action_type: ActionType | None = None,
    incident_id: uuid.UUID | None = None,
    agent_run_id: uuid.UUID | None = None,
    mine: Literal["pending_my_decision"] | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_approvals(
        ctx,
        status=status,
        action_type=action_type,
        incident_id=incident_id,
        agent_run_id=agent_run_id,
        pending_my_decision=mine == "pending_my_decision",
        cursor=cursor,
        limit=limit,
    )


@router.get("/approvals/{approval_id}", response_model=ApprovalDetailOut)
async def get_approval(ctx: CtxDep, approval_id: uuid.UUID, response: Response) -> Any:
    detail = await svc.get_approval(ctx, approval_id)
    _etag(response, detail.version)
    return detail


@router.post("/approvals", response_model=ApprovalOut, status_code=status.HTTP_201_CREATED)
async def create_approval(ctx: CtxDep, data: ApprovalCreate, response: Response) -> Any:
    row = await svc.create_request(
        ctx,
        action_type=data.action_type,
        payload=data.payload,
        justification=data.justification,
        incident_id=data.incident_id,
    )
    response.headers["Location"] = f"/api/v1/approvals/{row.id}"
    _etag(response, row.version)
    return row


@router.post("/approvals/{approval_id}/decision", response_model=ApprovalDetailOut)
async def decide(
    ctx: CtxDep,
    request: Request,
    approval_id: uuid.UUID,
    data: DecisionIn,
    version: IfMatch,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> Any:
    if not idempotency_key:
        raise ValidationProblem("Idempotency-Key header is required on approval decisions")
    req_hash = idempotency.request_hash("POST", request.url.path, {**data.model_dump(), "if_match": version})
    replay = await idempotency.lookup(ctx, idempotency_key, req_hash)
    if replay is not None:
        code, body = replay
        return JSONResponse(
            body, status_code=code, headers={"ETag": f'"{body.get("version")}"', "Idempotent-Replayed": "true"}
        )
    detail = await svc.decide(ctx, approval_id, data, version)
    body = jsonable_encoder(detail)
    await idempotency.store(ctx, idempotency_key, req_hash, 200, body)
    return JSONResponse(body, headers={"ETag": f'"{detail.version}"'})


@router.post("/approvals/{approval_id}/cancel", response_model=ApprovalDetailOut)
async def cancel(ctx: CtxDep, approval_id: uuid.UUID, version: IfMatch, response: Response) -> Any:
    detail = await svc.cancel(ctx, approval_id, version)
    _etag(response, detail.version)
    return detail


@router.post("/approvals/{approval_id}/retry-execution", response_model=ApprovalDetailOut)
async def retry_execution(ctx: CtxDep, approval_id: uuid.UUID, version: IfMatch, response: Response) -> Any:
    detail = await svc.retry_execution(ctx, approval_id, version)
    _etag(response, detail.version)
    return detail
