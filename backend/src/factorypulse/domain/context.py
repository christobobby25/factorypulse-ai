"""The unit-of-work context passed to every domain service: who is acting, inside which tenant transaction."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.authz.engine import ActorType, Assignment, Principal
from factorypulse.core.db import Database, set_tenant_context
from factorypulse.core.errors import UnauthorizedError
from factorypulse.db.models import RoleAssignment, User


@dataclass(frozen=True)
class BreakGlass:
    """Set on a context acting under a break-glass session (M9): where the platform admin came from."""

    session_id: uuid.UUID
    home_org_id: uuid.UUID
    expires_at: datetime


@dataclass
class Ctx:
    db: Database
    session: AsyncSession
    principal: Principal
    request_id: str | None = None
    trace_id: str | None = None
    break_glass: BreakGlass | None = None

    @property
    def org_id(self) -> uuid.UUID:
        return self.principal.org_id

    async def switch_tenant(self, org_id: uuid.UUID) -> None:
        """Re-point tenant context within the current transaction (platform-admin org bootstrap only)."""
        await set_tenant_context(
            self.session,
            org_id=org_id,
            user_id=self.principal.user_id,
            actor_type=self.principal.actor_type,
            is_platform_admin=self.principal.is_platform_admin,
        )


async def load_principal(session: AsyncSession, oid: uuid.UUID) -> Principal:
    """Resolve a token object id to a Principal and set tenant context on ``session``'s transaction."""
    row = (
        await session.execute(text("SELECT user_id, organization_id FROM auth_resolve_identity(:oid)"), {"oid": oid})
    ).first()
    if row is None:
        raise UnauthorizedError("User is not registered in FactoryPulse")
    user_id, org_id = row
    await set_tenant_context(session, org_id=org_id, user_id=user_id)
    user = (await session.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None or user.status != "ACTIVE":
        raise UnauthorizedError("User is disabled")
    if user.is_platform_admin:
        await set_tenant_context(session, org_id=org_id, user_id=user_id, is_platform_admin=True)
    assignments = (
        await session.execute(
            select(RoleAssignment).where(
                RoleAssignment.user_id == user_id,
                (RoleAssignment.expires_at.is_(None)) | (RoleAssignment.expires_at > text("now()")),
            )
        )
    ).scalars()
    return Principal(
        user_id=user.id,
        org_id=user.organization_id,
        actor_type=ActorType.USER,
        is_platform_admin=user.is_platform_admin,
        assignments=tuple(Assignment(a.role_key, a.scope_path, a.id) for a in assignments),
        display_name=user.display_name,
    )
