"""Asset hierarchy routes, generated per kind so every kind gets precise OpenAPI request/response schemas.

Note: no ``from __future__ import annotations`` here. FastAPI must see the real (per-kind) types.
"""

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response, status
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.core.errors import ValidationProblem
from factorypulse.domain import assets as svc
from factorypulse.domain.assets import ANCESTOR_FILTERS, AssetKind

router = APIRouter(tags=["assets"])

ALL_FILTERS = (
    "factory_id",
    "department_id",
    "line_id",
    "machine_id",
    "machine_model_id",
    "criticality",
    "country",
    "product_family",
    "machine_type",
    "sensor_type",
)
UUID_FILTERS = {"factory_id", "department_id", "line_id", "machine_id", "machine_model_id"}


class ListParams:
    def __init__(
        self,
        q: Annotated[str | None, Query(max_length=100, description="Search name / code")] = None,
        include_archived: bool = False,
        cursor: str | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        factory_id: uuid.UUID | None = None,
        department_id: uuid.UUID | None = None,
        line_id: uuid.UUID | None = None,
        machine_id: uuid.UUID | None = None,
        machine_model_id: uuid.UUID | None = None,
        criticality: str | None = None,
        country: str | None = None,
        product_family: str | None = None,
        machine_type: str | None = None,
        sensor_type: str | None = None,
    ) -> None:
        self.q, self.include_archived, self.cursor, self.limit = q, include_archived, cursor, limit
        self.filters: dict[str, Any] = {
            name: value for name, value in locals().items() if name in ALL_FILTERS and value is not None
        }


def _validate_filters(kind: AssetKind, filters: dict[str, Any]) -> None:
    allowed = set(kind.filter_fields) | {kind.parent_field} | set(ANCESTOR_FILTERS)
    # Ancestor filters only make sense for kinds below that ancestor.
    depth = ["factory", "department", "line", "machine", "sensor"]
    if kind.key in depth:
        allowed -= {f for f, k in ANCESTOR_FILTERS.items() if depth.index(k) >= depth.index(kind.key)}
    else:
        allowed -= set(ANCESTOR_FILTERS)
    unknown = set(filters) - allowed
    if unknown:
        raise ValidationProblem(f"Unsupported filter(s) for {kind.plural}: {', '.join(sorted(unknown))}")


def _etag(response: Response, row: Any) -> None:
    response.headers["ETag"] = f'"{row.version}"'


def _register(kind: AssetKind) -> None:
    Create, Update, Out = kind.create_schema, kind.update_schema, kind.out_schema

    class PageOut(BaseModel):
        items: list[Out]  # type: ignore[valid-type]
        next_cursor: str | None

    PageOut.__name__ = f"{Out.__name__}Page"
    base = f"/{kind.plural}"
    label = kind.key.replace("_", " ")

    @router.get(base, response_model=PageOut, summary=f"List {kind.plural}", operation_id=f"list_{kind.key}s")
    async def list_(ctx: CtxDep, params: Annotated[ListParams, Depends()]) -> Any:
        _validate_filters(kind, params.filters)
        page = await svc.list_assets(
            ctx,
            kind,
            filters=params.filters,
            q=params.q,
            include_archived=params.include_archived,
            cursor=params.cursor,
            limit=params.limit,
        )
        return {"items": page.items, "next_cursor": page.next_cursor}

    @router.post(
        base,
        response_model=Out,
        status_code=status.HTTP_201_CREATED,
        summary=f"Create a {label}",
        operation_id=f"create_{kind.key}",
    )
    async def create(ctx: CtxDep, data: Create, response: Response) -> Any:  # type: ignore[valid-type]
        row = await svc.create_asset(ctx, kind, data)
        _etag(response, row)
        response.headers["Location"] = f"/api/v1{base}/{row.id}"
        return row

    @router.get(f"{base}/{{ident}}", response_model=Out, summary=f"Get a {label}", operation_id=f"get_{kind.key}")
    async def get(ctx: CtxDep, ident: uuid.UUID, response: Response) -> Any:
        row = await svc.get_asset(ctx, kind, ident)
        _etag(response, row)
        return row

    @router.patch(
        f"{base}/{{ident}}",
        response_model=Out,
        summary=f"Update a {label}",
        operation_id=f"update_{kind.key}",
    )
    async def update(ctx: CtxDep, ident: uuid.UUID, data: Update, version: IfMatch, response: Response) -> Any:  # type: ignore[valid-type]
        row = await svc.update_asset(ctx, kind, ident, data, version)
        _etag(response, row)
        return row

    if kind.archivable:

        @router.delete(
            f"{base}/{{ident}}",
            response_model=Out,
            summary=f"Archive a {label}",
            operation_id=f"archive_{kind.key}",
        )
        async def archive(ctx: CtxDep, ident: uuid.UUID, version: IfMatch, response: Response) -> Any:
            row = await svc.archive_asset(ctx, kind, ident, version)
            _etag(response, row)
            return row


for _kind in svc.KINDS.values():
    _register(_kind)
