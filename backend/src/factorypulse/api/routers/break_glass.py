"""Break-glass access (M9, docs/runbooks/break-glass.md): platform admins open and end sessions; organizations see
every session on them."""

import uuid
from typing import Any

from fastapi import APIRouter, status

from factorypulse.api.deps import CtxDep
from factorypulse.domain import break_glass as svc
from factorypulse.domain.break_glass import BreakGlassSessionOut, BreakGlassStart

router = APIRouter(tags=["break-glass"])


@router.post("/platform/break-glass", response_model=BreakGlassSessionOut, status_code=status.HTTP_201_CREATED)
async def start_session(ctx: CtxDep, body: BreakGlassStart) -> Any:
    """Open a time-boxed, read-only session on another organization (platform admins only). Audited in both
    organizations; the organization's admins are notified. Act in it with the ``X-FP-Break-Glass`` header."""
    return await svc.start(ctx, body)


@router.get("/platform/break-glass", response_model=list[BreakGlassSessionOut])
async def my_sessions(ctx: CtxDep) -> Any:
    """The calling platform admin's sessions."""
    return await svc.mine(ctx)


@router.get("/break-glass-sessions", response_model=list[BreakGlassSessionOut])
async def organization_sessions(ctx: CtxDep) -> Any:
    """Break-glass sessions on the caller's organization (``audit_event:read``)."""
    return await svc.for_organization(ctx)


@router.post("/break-glass-sessions/{session_id}/end", response_model=BreakGlassSessionOut)
async def end_session(ctx: CtxDep, session_id: uuid.UUID) -> Any:
    """End a session now: the platform admin who opened it, or an org admin of the organization."""
    return await svc.end(ctx, session_id)
