"""Identity & administration: /me, organizations, users, role assignments, roles/permissions, audit log."""

import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response, status
from pydantic import BaseModel

from factorypulse.api.deps import CtxDep, IfMatch
from factorypulse.authz.catalog import get_catalog
from factorypulse.core.errors import NotFoundError
from factorypulse.db.models import Organization
from factorypulse.domain import identity as svc
from factorypulse.domain.identity import (
    AuditEventOut,
    OrganizationCreate,
    OrganizationOut,
    OrganizationUpdate,
    RoleAssignmentCreate,
    RoleAssignmentOut,
    UserCreate,
    UserOut,
    UserUpdate,
)

router = APIRouter()
Limit = Annotated[int, Query(ge=1, le=200)]


class BreakGlassOut(BaseModel):
    session_id: uuid.UUID
    home_organization_id: uuid.UUID
    expires_at: datetime


class MeOut(BaseModel):
    user: UserOut
    organization: OrganizationOut
    roles: list[RoleAssignmentOut]
    permissions: list[str]
    break_glass: BreakGlassOut | None = None  # set while a platform admin acts under a break-glass session (M9)


class OrganizationPage(BaseModel):
    items: list[OrganizationOut]
    next_cursor: str | None


class UserPage(BaseModel):
    items: list[UserOut]
    next_cursor: str | None


class AuditPage(BaseModel):
    items: list[AuditEventOut]
    next_cursor: str | None


class RoleOut(BaseModel):
    key: str
    name: str
    scope_types: list[str]
    assignable: bool
    permissions: list[str]


class PermissionOut(BaseModel):
    key: str
    resource: str
    action: str


class ChainVerification(BaseModel):
    intact: bool
    first_invalid_event_id: int | None


def _etag(response: Response, version: int) -> None:
    response.headers["ETag"] = f'"{version}"'


@router.get("/me", response_model=MeOut, tags=["identity"])
async def me(ctx: CtxDep) -> Any:
    glass = ctx.break_glass
    if glass is not None:
        # The admin's own record lives in their home organization; the session grants no role assignment rows.
        await ctx.switch_tenant(glass.home_org_id)
        user = await svc.get_user(ctx, ctx.principal.user_id)
        await ctx.switch_tenant(ctx.org_id)
        org = await ctx.session.get(Organization, ctx.org_id)
        return {
            "user": user,
            "organization": org,
            "roles": [],
            "permissions": ctx.principal.permission_keys,
            "break_glass": {
                "session_id": glass.session_id,
                "home_organization_id": glass.home_org_id,
                "expires_at": glass.expires_at,
            },
        }
    user = await svc.get_user(ctx, ctx.principal.user_id)
    org = await ctx.session.get(Organization, ctx.org_id)
    roles = await svc.list_assignments(ctx, ctx.principal.user_id)
    return {"user": user, "organization": org, "roles": roles, "permissions": ctx.principal.permission_keys}


# ---------------------------------------------------------------- organizations


@router.get("/organizations", response_model=OrganizationPage, tags=["organizations"])
async def list_organizations(ctx: CtxDep, cursor: str | None = None, limit: Limit = 50) -> Any:
    page = await svc.list_organizations(ctx, cursor, limit)
    return {"items": page.items, "next_cursor": page.next_cursor}


@router.post(
    "/organizations",
    response_model=OrganizationOut,
    status_code=status.HTTP_201_CREATED,
    tags=["organizations"],
)
async def create_organization(ctx: CtxDep, data: OrganizationCreate) -> Any:
    return await svc.create_organization(ctx, data)


@router.get("/organizations/current", response_model=OrganizationOut, tags=["organizations"])
async def get_current_organization(ctx: CtxDep, response: Response) -> Any:
    org = await svc.get_current_organization(ctx)
    _etag(response, org.version)
    return org


@router.patch("/organizations/current", response_model=OrganizationOut, tags=["organizations"])
async def update_current_organization(
    ctx: CtxDep, data: OrganizationUpdate, version: IfMatch, response: Response
) -> Any:
    org = await svc.update_current_organization(ctx, data, version)
    _etag(response, org.version)
    return org


# ---------------------------------------------------------------- users & role assignments


@router.get("/users", response_model=UserPage, tags=["users"])
async def list_users(
    ctx: CtxDep,
    q: Annotated[str | None, Query(max_length=100)] = None,
    status_: Annotated[str | None, Query(alias="status", pattern=r"^(ACTIVE|DISABLED)$")] = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    page = await svc.list_users(ctx, q, status_, cursor, limit)
    return {"items": page.items, "next_cursor": page.next_cursor}


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED, tags=["users"])
async def create_user(ctx: CtxDep, data: UserCreate, response: Response) -> Any:
    user = await svc.create_user(ctx, data)
    _etag(response, user.version)
    return user


@router.get("/users/{user_id}", response_model=UserOut, tags=["users"])
async def get_user(ctx: CtxDep, user_id: uuid.UUID, response: Response) -> Any:
    user = await svc.get_user(ctx, user_id)
    _etag(response, user.version)
    return user


@router.patch("/users/{user_id}", response_model=UserOut, tags=["users"])
async def update_user(ctx: CtxDep, user_id: uuid.UUID, data: UserUpdate, version: IfMatch, response: Response) -> Any:
    user = await svc.update_user(ctx, user_id, data, version)
    _etag(response, user.version)
    return user


@router.get("/users/{user_id}/role-assignments", response_model=list[RoleAssignmentOut], tags=["users"])
async def list_role_assignments(ctx: CtxDep, user_id: uuid.UUID) -> Any:
    return await svc.list_assignments(ctx, user_id)


@router.post(
    "/users/{user_id}/role-assignments",
    response_model=RoleAssignmentOut,
    status_code=status.HTTP_201_CREATED,
    tags=["users"],
)
async def create_role_assignment(ctx: CtxDep, user_id: uuid.UUID, data: RoleAssignmentCreate) -> Any:
    return await svc.create_assignment(ctx, user_id, data)


@router.delete("/role-assignments/{assignment_id}", status_code=status.HTTP_204_NO_CONTENT, tags=["users"])
async def delete_role_assignment(ctx: CtxDep, assignment_id: uuid.UUID) -> None:
    await svc.delete_assignment(ctx, assignment_id)


# ---------------------------------------------------------------- catalog


def _require_catalog_reader(ctx: Any) -> None:
    if not ctx.principal.has_anywhere("role_assignment:read"):
        raise NotFoundError()


@router.get("/roles", response_model=list[RoleOut], tags=["rbac"])
async def list_roles(ctx: CtxDep) -> Any:
    _require_catalog_reader(ctx)
    return [
        {
            "key": r.key,
            "name": r.name,
            "scope_types": sorted(r.scopes),
            "assignable": not r.platform_only,
            "permissions": sorted(r.permissions),
        }
        for r in get_catalog().roles.values()
    ]


@router.get("/permissions", response_model=list[PermissionOut], tags=["rbac"])
async def list_permissions(ctx: CtxDep) -> Any:
    _require_catalog_reader(ctx)
    return [{"key": k, "resource": k.split(":")[0], "action": k.split(":")[1]} for k in get_catalog().permission_keys]


# ---------------------------------------------------------------- audit


@router.get("/audit-events", response_model=AuditPage, tags=["audit"])
async def list_audit_events(
    ctx: CtxDep,
    actor_id: uuid.UUID | None = None,
    action: Annotated[str | None, Query(max_length=100, description="Exact, or a prefix ending in *")] = None,
    resource_type: Annotated[str | None, Query(max_length=64)] = None,
    resource_id: uuid.UUID | None = None,
    outcome: Annotated[str | None, Query(pattern=r"^(SUCCESS|DENIED|ERROR)$")] = None,
    since: Annotated[datetime | None, Query(alias="from")] = None,
    until: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: str | None = None,
    limit: Limit = 50,
) -> Any:
    page = await svc.list_audit_events(
        ctx,
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        outcome=outcome,
        since=since,
        until=until,
        cursor=cursor,
        limit=limit,
    )
    names = await svc.actor_names(ctx, page.items)
    return {"items": [AuditEventOut.of(e, names) for e in page.items], "next_cursor": page.next_cursor}


@router.get("/audit-events/verify", response_model=ChainVerification, tags=["audit"])
async def verify_audit_chain(ctx: CtxDep) -> Any:
    broken = await svc.verify_audit_chain(ctx)
    return {"intact": broken is None, "first_invalid_event_id": broken}
