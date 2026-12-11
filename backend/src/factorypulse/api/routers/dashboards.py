"""Dashboard summary API (M7): the Executive Dashboard and Factory Overview read model."""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Query

from factorypulse.api.deps import CtxDep
from factorypulse.domain import dashboards as svc
from factorypulse.domain.dashboards import DashboardSummary

router = APIRouter(tags=["dashboards"])


@router.get("/dashboards/summary", response_model=DashboardSummary)
async def dashboard_summary(
    ctx: CtxDep,
    factory_id: uuid.UUID | None = None,
    days: Annotated[int, Query(ge=1, le=92, description="Period for flows (production, incidents, agents)")] = 7,
) -> Any:
    """KPIs per domain, each only when the caller may read that domain, all within the caller's scopes. Sections
    the caller cannot read are null."""
    return await svc.summary(ctx, factory_id=factory_id, days=days)
