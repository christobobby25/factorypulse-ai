"""Liveness and readiness probes (Container Apps health probes, docker compose) and System Monitoring (M8)."""

from typing import Annotated, Any

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from factorypulse.api.deps import CtxDep
from factorypulse.domain import system as svc
from factorypulse.domain.system import MetricsSummary, SystemHealth

router = APIRouter(tags=["system"])  # probes, at the root
api_router = APIRouter(tags=["system"])  # under /api/v1


@router.get("/healthz", include_in_schema=False)
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz", include_in_schema=False)
async def readyz(request: Request) -> Any:
    try:
        async with request.app.state.db.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "unavailable", "database": "down"}, status_code=503)
    return {"status": "ok", "database": "up"}


@api_router.get("/system/health", response_model=SystemHealth)
async def system_health(ctx: CtxDep) -> Any:
    """Workers, queues, dead letters, telemetry freshness and agent health, as this tenant may see them."""
    return await svc.health(ctx)


@api_router.get("/system/metrics/summary", response_model=MetricsSummary)
async def system_metrics(ctx: CtxDep, hours: Annotated[int, Query(ge=1, le=168)] = 24) -> Any:
    """Tenant activity over the last ``hours``: totals and an hourly series."""
    return await svc.metrics_summary(ctx, hours)
