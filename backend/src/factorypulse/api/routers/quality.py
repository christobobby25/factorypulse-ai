"""Quality API (doc 05 §2.4): inspections, defects and the defect Pareto."""

import uuid
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep
from factorypulse.domain import quality as svc
from factorypulse.domain.quality import (
    Category,
    DefectCreate,
    DefectOut,
    InspectionCreate,
    InspectionDetailOut,
    InspectionOut,
    ParetoRow,
)

router = APIRouter(tags=["quality"])
Limit = Annotated[int, Query(ge=1, le=200)]
ParetoGroup = Literal["defect_code", "category", "machine", "lot", "supplier", "line"]


class InspectionPage(BaseModel):
    items: list[InspectionOut]
    next_cursor: str | None


class DefectPage(BaseModel):
    items: list[DefectOut]
    next_cursor: str | None


@router.get("/quality-inspections", response_model=InspectionPage)
async def list_inspections(
    ctx: CtxDep,
    line_id: uuid.UUID | None = None,
    batch_id: uuid.UUID | None = None,
    result: Literal["PASS", "FAIL", "CONDITIONAL"] | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    page = await svc.list_inspections(
        ctx, line_id=line_id, batch_id=batch_id, result=result, cursor=cursor, limit=limit
    )
    return InspectionPage(items=[svc.inspection_out(r) for r in page.items], next_cursor=page.next_cursor)


@router.get("/quality-inspections/{inspection_id}", response_model=InspectionDetailOut)
async def get_inspection(ctx: CtxDep, inspection_id: uuid.UUID) -> Any:
    return await svc.get_inspection(ctx, inspection_id)


@router.post("/quality-inspections", response_model=InspectionDetailOut, status_code=status.HTTP_201_CREATED)
async def record_inspection(ctx: CtxDep, data: InspectionCreate, response: Response) -> Any:
    row = await svc.record_inspection(ctx, data)
    response.headers["Location"] = f"/api/v1/quality-inspections/{row.id}"
    return await svc.get_inspection(ctx, row.id)


@router.get("/defects", response_model=DefectPage)
async def list_defects(
    ctx: CtxDep,
    line_id: uuid.UUID | None = None,
    machine_id: uuid.UUID | None = None,
    lot_id: uuid.UUID | None = None,
    category: Category | None = None,
    since: datetime | None = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    return await svc.list_defects(
        ctx,
        line_id=line_id,
        machine_id=machine_id,
        lot_id=lot_id,
        category=category,
        since=since,
        cursor=cursor,
        limit=limit,
    )


@router.get("/defects/pareto", response_model=list[ParetoRow])
async def pareto(
    ctx: CtxDep,
    group_by: ParetoGroup = "defect_code",
    start: Annotated[datetime | None, Query(alias="from")] = None,
    end: Annotated[datetime | None, Query(alias="to")] = None,
    line_id: uuid.UUID | None = None,
    factory_id: uuid.UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> Any:
    return await svc.pareto(
        ctx, group_by=group_by, start=start, end=end, line_id=line_id, factory_id=factory_id, limit=limit
    )


@router.get("/defects/{defect_id}", response_model=DefectOut)
async def get_defect(ctx: CtxDep, defect_id: uuid.UUID) -> Any:
    return await svc.get_defect(ctx, defect_id)


@router.post("/defects", response_model=DefectOut, status_code=status.HTTP_201_CREATED)
async def create_defect(ctx: CtxDep, data: DefectCreate, response: Response) -> Any:
    row = await svc.create_defect(ctx, data)
    response.headers["Location"] = f"/api/v1/defects/{row.id}"
    return row
