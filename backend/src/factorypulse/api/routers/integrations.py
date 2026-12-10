"""ERP/MES integration feed (doc 05 §2.6). Service principals only; idempotent per (source, event_id)."""

from typing import Any

from fastapi import APIRouter, Response

from factorypulse.api.deps import CtxDep
from factorypulse.domain import integrations as svc
from factorypulse.domain.integrations import IntegrationEventIn, IntegrationResultOut

router = APIRouter(tags=["integrations"])


@router.post("/integrations/erp/events", response_model=IntegrationResultOut)
async def ingest(ctx: CtxDep, data: IntegrationEventIn, response: Response) -> Any:
    """Applies one ERP/MES event. A replay of an event already applied returns the stored result (200)."""
    result = await svc.ingest(ctx, data)
    response.status_code = 200 if result.replayed else 201
    return result
