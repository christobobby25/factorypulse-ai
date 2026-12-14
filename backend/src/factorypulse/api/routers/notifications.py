"""The caller's in-app notifications (M9, doc 05 §2.1a)."""

from typing import Annotated, Any

from fastapi import APIRouter, Query
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep
from factorypulse.domain import notifications as svc
from factorypulse.domain.notifications import MarkRead, NotificationPage

router = APIRouter(tags=["notifications"])


class MarkReadResult(BaseModel):
    updated: int
    unread: int


@router.get("/notifications", response_model=NotificationPage)
async def list_notifications(
    ctx: CtxDep,
    unread: bool = False,
    cursor: str | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Any:
    return await svc.list_notifications(ctx, unread, cursor, limit)


@router.post("/notifications/read", response_model=MarkReadResult)
async def mark_read(ctx: CtxDep, body: MarkRead) -> Any:
    """Mark the given notifications (or all, when ``ids`` is omitted) as read."""
    updated = await svc.mark_read(ctx, body)
    return MarkReadResult(updated=updated, unread=await svc.unread_count(ctx))
