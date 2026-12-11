"""Organizations, users and scoped role assignments, including anti-escalation rules (docs 03 §3 note 3)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, EmailStr, Field
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from factorypulse.authz.catalog import ScopeType, get_catalog
from factorypulse.authz.engine import ROOT, org_path
from factorypulse.core.errors import (
    ForbiddenError,
    NotFoundError,
    PreconditionFailedError,
    ValidationProblem,
)
from factorypulse.core.ids import uuid7
from factorypulse.db.models import AuditEvent, Organization, RoleAssignment, User
from factorypulse.domain import audit
from factorypulse.domain.assets import KINDS
from factorypulse.domain.common import (
    Page,
    conflict_from_integrity,
    decode_cursor,
    encode_cursor,
    like_pattern,
    make_page,
    paginate_by_id,
    require,
    scope_filter,
)
from factorypulse.domain.context import Ctx

# ------------------------------------------------------------------ schemas


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class UserCreate(_In):
    email: EmailStr
    display_name: str = Field(min_length=1, max_length=200)
    entra_object_id: uuid.UUID


class UserUpdate(_In):
    display_name: str | None = Field(default=None, min_length=1, max_length=200)
    status: str | None = Field(default=None, pattern=r"^(ACTIVE|DISABLED)$")


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    organization_id: uuid.UUID
    email: str
    display_name: str
    status: str
    is_platform_admin: bool
    version: int
    created_at: datetime


class OrganizationCreate(_In):
    slug: str = Field(min_length=2, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str = Field(min_length=1, max_length=200)
    first_admin: UserCreate


class OrganizationUpdate(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    settings: dict[str, Any] | None = None


class OrganizationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    slug: str
    name: str
    status: str
    settings: dict[str, Any]
    version: int
    created_at: datetime


class RoleAssignmentCreate(_In):
    role_key: str = Field(min_length=1, max_length=64)
    scope_type: ScopeType
    scope_id: uuid.UUID
    expires_at: datetime | None = None


class RoleAssignmentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: uuid.UUID
    user_id: uuid.UUID
    role_key: str
    scope_type: str
    scope_id: uuid.UUID
    expires_at: datetime | None
    created_at: datetime
    created_by: uuid.UUID | None


class AuditEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    occurred_at: datetime
    actor_type: str
    actor_id: uuid.UUID | None
    action: str
    resource_type: str
    resource_id: uuid.UUID | None
    outcome: str
    details: dict[str, Any]
    request_id: str | None
    hash: str
    actor_name: str | None = None  # M8: the user's display name, for people (agents and the system have none)

    @classmethod
    def of(cls, e: AuditEvent, names: dict[uuid.UUID, str] | None = None) -> AuditEventOut:
        data = {k: getattr(e, k) for k in cls.model_fields if k not in ("hash", "actor_name")}
        name = (names or {}).get(e.actor_id) if e.actor_id else None
        return cls(**data, hash=e.hash.hex(), actor_name=name)


# ------------------------------------------------------------------ organizations


async def list_organizations(ctx: Ctx, cursor: str | None, limit: int) -> Page[Organization]:
    # RLS: members see their own org; platform admins see all organization metadata.
    rows = list(
        (await ctx.session.execute(paginate_by_id(select(Organization), Organization.id, cursor, limit))).scalars()
    )
    return make_page(rows, limit, lambda r: r.id)


async def get_current_organization(ctx: Ctx) -> Organization:
    await require(ctx, "organization:read", org_path(ctx.org_id), "organization", ctx.org_id)
    org = await ctx.session.get(Organization, ctx.org_id)
    if org is None:
        raise NotFoundError("Organization not found")
    return org


async def update_current_organization(ctx: Ctx, data: OrganizationUpdate, if_match: int) -> Organization:
    org = await get_current_organization(ctx)
    await require(ctx, "organization:update", org.scope_path, "organization", org.id)
    if org.version != if_match:
        raise PreconditionFailedError(f"Current version is {org.version}")
    changes = data.model_dump(exclude_unset=True)
    for k, v in changes.items():
        setattr(org, k, v)
    org.version += 1
    org.updated_by = ctx.principal.user_id
    await ctx.session.flush()
    await audit.record(ctx, "organization.update", "organization", org.id, details={"changed": sorted(changes)})
    return org


async def create_organization(ctx: Ctx, data: OrganizationCreate) -> Organization:
    """Platform admin: create an organization and its first Organization Admin (matrix note 2)."""
    await require(ctx, "organization:create", ROOT, "organization", None)
    org_id = uuid7()
    org = Organization(
        id=org_id,
        slug=data.slug,
        name=data.name,
        scope_path=org_path(org_id),
        created_by=ctx.principal.user_id,
        updated_by=ctx.principal.user_id,
    )
    ctx.session.add(org)
    try:
        await ctx.session.flush()
    except IntegrityError as exc:
        raise conflict_from_integrity(exc, "organization") from exc
    await audit.record(ctx, "organization.create", "organization", org_id, details={"slug": data.slug})

    # Bootstrap the tenant: switch RLS context to the new org for the admin user + assignment.
    await ctx.switch_tenant(org_id)
    admin = await _insert_user(ctx, org_id, data.first_admin)
    ctx.session.add(
        RoleAssignment(
            id=uuid7(),
            organization_id=org_id,
            user_id=admin.id,
            role_key="org_admin",
            scope_type=ScopeType.ORG,
            scope_id=org_id,
            scope_path=org_path(org_id),
            created_by=ctx.principal.user_id,
        )
    )
    await ctx.session.flush()
    await audit.record(
        ctx,
        "organization.bootstrap",
        "organization",
        org_id,
        org_id=org_id,
        details={"first_admin_user_id": str(admin.id)},
    )
    await ctx.switch_tenant(ctx.org_id)
    return org


# ------------------------------------------------------------------ users


async def _insert_user(ctx: Ctx, org_id: uuid.UUID, data: UserCreate) -> User:
    user = User(
        id=uuid7(),
        organization_id=org_id,
        entra_object_id=data.entra_object_id,
        email=str(data.email).lower(),
        display_name=data.display_name,
        created_by=ctx.principal.user_id,
        updated_by=ctx.principal.user_id,
    )
    ctx.session.add(user)
    try:
        await ctx.session.flush()
    except IntegrityError as exc:
        raise conflict_from_integrity(exc, "user") from exc
    return user


async def _visible_user(ctx: Ctx, user_id: uuid.UUID) -> User:
    user = (await ctx.session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise NotFoundError("User not found")
    paths = ctx.principal.allowed_paths("user:read")
    if paths is None or org_path(ctx.org_id) in paths or user.id == ctx.principal.user_id:
        return user
    # Scoped readers (e.g. a Plant Manager) see users holding an assignment inside their scope.
    predicate = scope_filter(RoleAssignment.scope_path, paths)
    found = await ctx.session.scalar(
        select(func.count()).select_from(RoleAssignment).where(RoleAssignment.user_id == user_id, predicate)  # type: ignore[arg-type]
    )
    if not found:
        raise NotFoundError("User not found")
    return user


async def list_users(ctx: Ctx, q: str | None, status: str | None, cursor: str | None, limit: int) -> Page[User]:
    paths = ctx.principal.allowed_paths("user:read")
    if paths is not None and not paths:
        await audit.record_denial(ctx, "user:read", "user", None)
        raise ForbiddenError("Missing permission user:read")
    stmt = select(User)
    if paths is not None and org_path(ctx.org_id) not in paths:
        in_scope = select(RoleAssignment.user_id).where(scope_filter(RoleAssignment.scope_path, paths))  # type: ignore[arg-type]
        stmt = stmt.where(User.id.in_(in_scope))
    if q:
        pattern = like_pattern(q)
        stmt = stmt.where(User.email.ilike(pattern) | User.display_name.ilike(pattern))
    if status:
        stmt = stmt.where(User.status == status)
    rows = list((await ctx.session.execute(paginate_by_id(stmt, User.id, cursor, limit))).scalars())
    return make_page(rows, limit, lambda r: r.id)


async def get_user(ctx: Ctx, user_id: uuid.UUID) -> User:
    if user_id != ctx.principal.user_id and not ctx.principal.has_anywhere("user:read"):
        raise NotFoundError("User not found")
    return await _visible_user(ctx, user_id)


async def create_user(ctx: Ctx, data: UserCreate) -> User:
    await require(ctx, "user:create", org_path(ctx.org_id), "user", None)
    user = await _insert_user(ctx, ctx.org_id, data)
    await audit.record(ctx, "user.create", "user", user.id, details={"email": user.email})
    return user


async def update_user(ctx: Ctx, user_id: uuid.UUID, data: UserUpdate, if_match: int) -> User:
    user = await get_user(ctx, user_id)
    await require(ctx, "user:update", org_path(ctx.org_id), "user", user_id)
    changes = data.model_dump(exclude_unset=True)
    if "status" in changes and user_id == ctx.principal.user_id:
        raise ForbiddenError("You cannot change your own status")
    if user.version != if_match:
        raise PreconditionFailedError(f"Current version is {user.version}")
    for k, v in changes.items():
        setattr(user, k, v)
    user.version += 1
    user.updated_by = ctx.principal.user_id
    await ctx.session.flush()
    await audit.record(ctx, "user.update", "user", user_id, details={"changes": changes})
    return user


# ------------------------------------------------------------------ role assignments


async def _scope_path_for(ctx: Ctx, scope_type: ScopeType, scope_id: uuid.UUID) -> str:
    if scope_type is ScopeType.ORG:
        if scope_id != ctx.org_id:
            raise NotFoundError("Scope not found")
        return org_path(ctx.org_id)
    kind = KINDS[{ScopeType.FACTORY: "factory", ScopeType.DEPARTMENT: "department", ScopeType.LINE: "line"}[scope_type]]
    model: Any = kind.model
    path = await ctx.session.scalar(select(model.scope_path).where(model.id == scope_id, model.archived_at.is_(None)))
    if path is None:
        raise NotFoundError("Scope not found")
    return str(path)


async def list_assignments(ctx: Ctx, user_id: uuid.UUID) -> list[RoleAssignment]:
    await _visible_user(ctx, user_id)
    if user_id != ctx.principal.user_id and not ctx.principal.has_anywhere("role_assignment:read"):
        raise NotFoundError("User not found")
    stmt = select(RoleAssignment).where(RoleAssignment.user_id == user_id).order_by(RoleAssignment.created_at)
    if user_id != ctx.principal.user_id:
        predicate = scope_filter(RoleAssignment.scope_path, ctx.principal.allowed_paths("role_assignment:read"))
        if predicate is not None:
            stmt = stmt.where(predicate)
    return list((await ctx.session.execute(stmt)).scalars())


async def create_assignment(ctx: Ctx, user_id: uuid.UUID, data: RoleAssignmentCreate) -> RoleAssignment:
    """Anti-escalation rules:
    1. requires ``role_assignment:create`` over the target scope;
    2. platform-only roles are never assignable through the API (also enforced by a DB trigger);
    3. nobody may grant, change or revoke their own assignments;
    4. ``org_admin`` may only be granted at ORG scope (role scope types, also enforced by a DB trigger);
    5. the scope must exist, be active and belong to the caller's organization.
    """
    catalog = get_catalog()
    role = catalog.roles.get(data.role_key)
    if role is None:
        raise ValidationProblem(f"Unknown role {data.role_key}")
    if role.platform_only:
        await audit.record_denial(ctx, "role_assignment:create", "role_assignment", None)
        raise ForbiddenError("This role cannot be assigned")
    if data.scope_type not in role.scopes:
        raise ValidationProblem(
            f"Role {role.key} can be scoped to {', '.join(sorted(role.scopes))}, not {data.scope_type}"
        )
    if user_id == ctx.principal.user_id:
        await audit.record_denial(ctx, "role_assignment:create", "role_assignment", None)
        raise ForbiddenError("You cannot change your own role assignments")
    if data.expires_at is not None and data.expires_at <= datetime.now(UTC):
        raise ValidationProblem("expires_at must be in the future")
    target = await _visible_user(ctx, user_id)
    path = await _scope_path_for(ctx, data.scope_type, data.scope_id)
    await require(ctx, "role_assignment:create", path, "role_assignment", None)

    assignment = RoleAssignment(
        id=uuid7(),
        organization_id=ctx.org_id,
        user_id=target.id,
        role_key=role.key,
        scope_type=data.scope_type,
        scope_id=data.scope_id,
        scope_path=path,
        expires_at=data.expires_at,
        created_by=ctx.principal.user_id,
    )
    ctx.session.add(assignment)
    try:
        await ctx.session.flush()
    except IntegrityError as exc:
        raise conflict_from_integrity(exc, "role assignment") from exc
    await audit.record(
        ctx,
        "role_assignment.create",
        "role_assignment",
        assignment.id,
        details={
            "user_id": str(user_id),
            "role": role.key,
            "scope_type": data.scope_type,
            "scope_id": str(data.scope_id),
        },
    )
    await ctx.session.refresh(assignment)
    return assignment


async def delete_assignment(ctx: Ctx, assignment_id: uuid.UUID) -> None:
    assignment = await ctx.session.get(RoleAssignment, assignment_id)
    if assignment is None or not ctx.principal.has("role_assignment:read", assignment.scope_path):
        raise NotFoundError("Role assignment not found")
    if assignment.user_id == ctx.principal.user_id:
        await audit.record_denial(ctx, "role_assignment:delete", "role_assignment", assignment_id)
        raise ForbiddenError("You cannot change your own role assignments")
    await require(ctx, "role_assignment:delete", assignment.scope_path, "role_assignment", assignment_id)
    await ctx.session.delete(assignment)
    await ctx.session.flush()
    await audit.record(
        ctx,
        "role_assignment.delete",
        "role_assignment",
        assignment_id,
        details={"user_id": str(assignment.user_id), "role": assignment.role_key},
    )


# ------------------------------------------------------------------ audit log


async def list_audit_events(
    ctx: Ctx,
    *,
    actor_id: uuid.UUID | None,
    action: str | None,
    resource_type: str | None,
    resource_id: uuid.UUID | None,
    outcome: str | None,
    since: datetime | None,
    until: datetime | None,
    cursor: str | None,
    limit: int,
) -> Page[AuditEvent]:
    await require(ctx, "audit_event:read", org_path(ctx.org_id), "audit_event", None)
    limit = max(1, min(limit, 200))
    stmt = select(AuditEvent)
    if action and action.endswith("*"):  # prefix filter, e.g. ``approval.*``
        stmt = stmt.where(AuditEvent.action.like(like_pattern(action[:-1]).removeprefix("%")))
        action = None
    for column, value in (
        (AuditEvent.actor_id, actor_id),
        (AuditEvent.action, action),
        (AuditEvent.resource_type, resource_type),
        (AuditEvent.resource_id, resource_id),
        (AuditEvent.outcome, outcome),
    ):
        if value is not None:
            stmt = stmt.where(column == value)
    if since:
        stmt = stmt.where(AuditEvent.occurred_at >= since)
    if until:
        stmt = stmt.where(AuditEvent.occurred_at < until)
    if cursor:  # newest first; the cursor encodes the last seen id as a UUID-shaped token
        stmt = stmt.where(AuditEvent.id < decode_cursor(cursor).int)
    rows = list((await ctx.session.execute(stmt.order_by(AuditEvent.id.desc()).limit(limit + 1))).scalars())
    if len(rows) > limit:
        rows = rows[:limit]
        return Page(rows, encode_cursor(uuid.UUID(int=rows[-1].id)))
    return Page(rows, None)


async def actor_names(ctx: Ctx, events: list[AuditEvent]) -> dict[uuid.UUID, str]:
    ids = {e.actor_id for e in events if e.actor_id is not None}
    if not ids:
        return {}
    rows = await ctx.session.execute(select(User.id, User.display_name).where(User.id.in_(ids)))
    return {r.id: r.display_name for r in rows}


async def verify_audit_chain(ctx: Ctx) -> int | None:
    await require(ctx, "audit_event:read", org_path(ctx.org_id), "audit_event", None)
    result = await ctx.session.scalar(text("SELECT audit_verify_chain(:org)"), {"org": ctx.org_id})
    return int(result) if result is not None else None
