"""Digital twin API (ADR-0003, M7): the hierarchy, equipment relationships and live state as a graph; DTDL export."""

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query

from factorypulse.api.deps import CtxDep
from factorypulse.domain import twin as svc
from factorypulse.domain.twin import TwinGraph

router = APIRouter(tags=["twin"])


@router.get("/twin/graph", response_model=TwinGraph)
async def twin_graph(
    ctx: CtxDep,
    root: Annotated[uuid.UUID | None, Query(description="Organization, factory, department or line id")] = None,
    depth: Annotated[int | None, Query(ge=1, le=5, description="Levels below the root (default: to machines)")] = None,
    include_sensors: bool = False,
) -> Any:
    return await svc.graph(ctx, root=root, depth=depth, include_sensors=include_sensors)


@router.get("/twin/export")
async def twin_export(
    ctx: CtxDep,
    format: Literal["dtdl"] = "dtdl",
    root: uuid.UUID | None = None,
) -> dict[str, Any]:
    """DTDL v3 models plus twins and relationships, shaped as an Azure Digital Twins import job."""
    return await svc.export_dtdl(ctx, root=root)
