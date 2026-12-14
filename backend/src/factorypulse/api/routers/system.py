"""Liveness and readiness probes (Container Apps health probes, docker compose) and System Monitoring (M8)."""

from typing import Annotated, Any

from fastapi import APIRouter, Path, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text

from factorypulse.api.deps import CtxDep
from factorypulse.domain import system as svc
from factorypulse.domain.system import DeadLetter, DeadLetterDetail, DeadLetterResolution, MetricsSummary, SystemHealth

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


Seq = Annotated[int, Path(ge=1)]


@api_router.get("/system/dead-letters", response_model=list[DeadLetter])
async def list_dead_letters(
    ctx: CtxDep,
    queue: Annotated[str | None, Query(max_length=64)] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> Any:
    """This organization's dead-lettered messages on the Postgres bus, newest first (409 on Service Bus)."""
    return await svc.list_dead_letters(ctx, queue, limit)


@api_router.get("/system/dead-letters/{seq}", response_model=DeadLetterDetail)
async def get_dead_letter(ctx: CtxDep, seq: Seq) -> Any:
    """One dead letter with its CloudEvent envelope, error and replay eligibility."""
    return await svc.get_dead_letter(ctx, seq)


@api_router.post("/system/dead-letters/{seq}/replay", response_model=DeadLetterResolution)
async def replay_dead_letter(ctx: CtxDep, seq: Seq) -> Any:
    """Put the message back on its queue with a fresh attempt budget. Audited."""
    return await svc.resolve_dead_letter(ctx, seq, "REPLAY")


@api_router.post("/system/dead-letters/{seq}/discard", response_model=DeadLetterResolution)
async def discard_dead_letter(ctx: CtxDep, seq: Seq) -> Any:
    """Mark the message as handled without delivering it (kept for the record). Audited."""
    return await svc.resolve_dead_letter(ctx, seq, "DISCARD")
