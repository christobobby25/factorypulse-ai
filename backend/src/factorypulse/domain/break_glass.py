"""Break-glass access (M9, doc 03 note 13, docs/runbooks/break-glass.md).

A platform admin has no access to tenant business data. When an organization needs hands-on support (an
incident, a suspected data problem) and cannot share screens, a platform admin may open a **break-glass session**:

* **Time-boxed:** 15 minutes to 4 hours (database check), one open session per admin and organization.
* **Justified:** a reason (20+ characters) and a ticket reference, both recorded.
* **Read-only:** while acting in the organization (``X-FP-Break-Glass: <session id>`` on each request) the admin
  holds exactly the **Auditor** role at organization scope, and nothing from their platform role.
* **Visible to the tenant:** the start, every request and the end are written to the *organization's own* audit
  chain; its org admins get a HIGH notification at once and may end the session themselves.
* **Alerted:** ``fp.security.break_glass`` and a WARNING log line feed an Azure Monitor alert (doc 07 §5).
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from factorypulse.authz.engine import ActorType, Assignment, Principal, org_path
from factorypulse.core import telemetry
from factorypulse.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationProblem
from factorypulse.core.ids import uuid7
from factorypulse.domain import audit
from factorypulse.domain.common import require
from factorypulse.domain.context import BreakGlass, Ctx
from factorypulse.domain.notifications import holders, notify

log = logging.getLogger(__name__)
HEADER = "X-FP-Break-Glass"
ROLE = "auditor"  # what a break-glass session grants inside the organization


class BreakGlassStart(BaseModel):
    model_config = ConfigDict(extra="forbid")
    organization_id: uuid.UUID
    reason: str = Field(min_length=20, max_length=1000)
    ticket: str = Field(min_length=3, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9._#/-]*$")
    duration_minutes: int = Field(default=60, ge=15, le=240)


class BreakGlassSessionOut(BaseModel):
    id: uuid.UUID
    organization_id: uuid.UUID
    organization_name: str | None = None
    user_id: uuid.UUID | None = None
    user_name: str | None = None
    reason: str
    ticket: str
    started_at: datetime
    expires_at: datetime
    ended_at: datetime | None
    active: bool


def _out(row: dict[str, object]) -> BreakGlassSessionOut:
    now = datetime.now(UTC)
    expires = row["expires_at"]
    assert isinstance(expires, datetime)
    return BreakGlassSessionOut.model_validate({**row, "active": row.get("ended_at") is None and expires > now})


def _platform_admin(ctx: Ctx) -> None:
    if not ctx.principal.is_platform_admin:
        raise ForbiddenError("Only platform admins can use break-glass access")


async def _audit_both(ctx: Ctx, target: uuid.UUID, action: str, session_id: uuid.UUID, details: dict[str, Any]) -> None:
    """Record in the target organization's chain (for the tenant) and the platform organization's (for us)."""
    await audit.record(ctx, action, "break_glass_session", session_id, details=details, org_id=target)
    await ctx.session.flush()  # written under the target's tenant context, before switching back
    if target != ctx.org_id:
        await ctx.switch_tenant(ctx.org_id)
        await audit.record(ctx, action, "break_glass_session", session_id, details=details)


async def start(ctx: Ctx, data: BreakGlassStart) -> BreakGlassSessionOut:
    _platform_admin(ctx)
    if data.organization_id == ctx.org_id:
        raise ValidationProblem("Break-glass is for another organization; your own needs no break-glass")
    org = (
        await ctx.session.execute(
            text("SELECT id, name, status FROM organizations WHERE id = :o"), {"o": data.organization_id}
        )
    ).first()
    if org is None:
        raise NotFoundError("Organization not found")
    if org.status != "ACTIVE":
        raise ConflictError(f"The organization is {org.status}")
    session_id = uuid7()
    started = datetime.now(UTC)
    expires = started + timedelta(minutes=data.duration_minutes)
    await ctx.switch_tenant(org.id)
    try:
        async with ctx.session.begin_nested():
            await ctx.session.execute(
                text("""INSERT INTO break_glass_sessions (id, organization_id, user_id, reason, ticket, started_at,
                                                          expires_at)
                        VALUES (:id, :org, :user, :reason, :ticket, :started, :expires)"""),
                {
                    "id": session_id,
                    "org": org.id,
                    "user": ctx.principal.user_id,
                    "reason": data.reason,
                    "ticket": data.ticket,
                    "started": started,
                    "expires": expires,
                },
            )
    except IntegrityError as exc:
        raise ConflictError("You already have an open break-glass session for this organization") from exc
    admins = await holders(ctx.session, "role_assignment:delete", org_path(org.id))
    await notify(
        ctx.session,
        org.id,
        admins,
        kind="BREAK_GLASS",
        severity="HIGH",
        title=f"Break-glass access opened by platform admin {ctx.principal.display_name}",
        body=f"Ticket {data.ticket}, until {expires:%Y-%m-%d %H:%M} UTC, read-only. Reason: {data.reason}",
        link="/admin/audit",
        resource_type="break_glass_session",
        resource_id=session_id,
        event_id=session_id,
    )
    details = {"ticket": data.ticket, "reason": data.reason, "expires_at": expires.isoformat(), "role": ROLE}
    await _audit_both(ctx, org.id, "break_glass.start", session_id, details)
    telemetry.break_glass.add(1, {"event": "start"})
    log.warning(
        "break-glass session opened",
        extra={"session_id": str(session_id), "target_org": str(org.id), "ticket": data.ticket},
    )
    return BreakGlassSessionOut(
        id=session_id,
        organization_id=org.id,
        organization_name=org.name,
        user_id=ctx.principal.user_id,
        user_name=ctx.principal.display_name,
        reason=data.reason,
        ticket=data.ticket,
        started_at=started,
        expires_at=expires,
        ended_at=None,
        active=True,
    )


async def mine(ctx: Ctx) -> list[BreakGlassSessionOut]:
    """The calling platform admin's sessions, across organizations."""
    _platform_admin(ctx)
    rows = (await ctx.session.execute(text("SELECT * FROM break_glass_mine()"))).mappings()
    return [_out(dict(r)) for r in rows]


async def for_organization(ctx: Ctx) -> list[BreakGlassSessionOut]:
    """Every break-glass session on the caller's organization (its auditors and admins)."""
    await require(ctx, "audit_event:read", org_path(ctx.org_id), "break_glass_session", None)
    rows = (
        await ctx.session.execute(
            text("""SELECT s.id, s.organization_id, s.user_id, s.reason, s.ticket, s.started_at, s.expires_at,
                           s.ended_at, u.display_name AS user_name
                    FROM break_glass_sessions s LEFT JOIN users u ON u.id = s.user_id
                    ORDER BY s.started_at DESC LIMIT 50""")
        )
    ).mappings()
    return [_out(dict(r)) for r in rows]


async def end(ctx: Ctx, session_id: uuid.UUID) -> BreakGlassSessionOut:
    """End a session early: by the platform admin who opened it, or by an org admin of the organization."""
    if ctx.principal.is_platform_admin:
        target = await ctx.session.scalar(
            text("SELECT organization_id FROM break_glass_mine() WHERE id = :id"), {"id": session_id}
        )
        if target is None:
            raise NotFoundError("Break-glass session not found")
        await ctx.switch_tenant(target)
    else:
        await require(ctx, "role_assignment:delete", org_path(ctx.org_id), "break_glass_session", session_id)
        target = ctx.org_id
    row = (
        (
            await ctx.session.execute(
                text("""UPDATE break_glass_sessions SET ended_at = now(), ended_by = :user
                        WHERE id = :id AND ended_at IS NULL
                        RETURNING id, organization_id, user_id, reason, ticket, started_at, expires_at, ended_at"""),
                {"id": session_id, "user": ctx.principal.user_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        exists = await ctx.session.scalar(text("SELECT 1 FROM break_glass_sessions WHERE id = :id"), {"id": session_id})
        if not exists:
            raise NotFoundError("Break-glass session not found")
        raise ConflictError("The session has already ended")
    out = _out(dict(row))
    details = {"ended_by": str(ctx.principal.user_id), "by_platform_admin": ctx.principal.is_platform_admin}
    if ctx.principal.is_platform_admin:
        await _audit_both(ctx, target, "break_glass.end", session_id, details)
    else:
        await audit.record(ctx, "break_glass.end", "break_glass_session", session_id, details=details)
    telemetry.break_glass.add(1, {"event": "end"})
    return out


# ------------------------------------------------------------------ acting under a session


async def resolve(ctx: Ctx, header: str, method: str, path: str) -> Ctx:
    """Turn the platform admin's context into a read-only one inside the session's organization, and audit the
    request in that organization's chain (in its own transaction, so it is kept even if the request fails)."""
    if not ctx.principal.is_platform_admin:
        raise ForbiddenError(f"{HEADER} is only accepted from platform admins")
    try:
        session_id = uuid.UUID(header)
    except ValueError as exc:
        raise ValidationProblem(f"{HEADER} must be a session id") from exc
    row = (
        await ctx.session.execute(
            text("SELECT organization_id, expires_at FROM break_glass_resolve(:s, :u)"),
            {"s": session_id, "u": ctx.principal.user_id},
        )
    ).first()
    if row is None:
        raise ForbiddenError("The break-glass session is not active (ended, expired or not yours)")
    target: uuid.UUID = row.organization_id
    principal = Principal(
        user_id=ctx.principal.user_id,
        org_id=target,
        actor_type=ActorType.PLATFORM_ADMIN,  # recorded as such in every audit event
        is_platform_admin=False,  # no platform grants inside the tenant
        assignments=(Assignment(ROLE, org_path(target)),),
        display_name=f"{ctx.principal.display_name} (break-glass)",
    )
    acting = Ctx(
        db=ctx.db,
        session=ctx.session,
        principal=principal,
        request_id=ctx.request_id,
        trace_id=ctx.trace_id,
        break_glass=BreakGlass(session_id=session_id, home_org_id=ctx.org_id, expires_at=row.expires_at),
    )
    await acting.switch_tenant(target)
    try:
        async with ctx.db.transaction(org_id=target, user_id=principal.user_id) as session:
            await session.execute(
                text("""INSERT INTO audit_events (organization_id, actor_type, actor_id, action, resource_type,
                            resource_id, outcome, details, request_id, trace_id)
                        VALUES (:org, 'PLATFORM_ADMIN', :user, 'break_glass.access', 'break_glass_session', :sid,
                                'SUCCESS', CAST(:details AS jsonb), :rid, :tid)"""),
                {
                    "org": target,
                    "user": principal.user_id,
                    "sid": session_id,
                    "details": json.dumps({"method": method, "path": path[:300]}),
                    "rid": ctx.request_id,
                    "tid": ctx.trace_id,
                },
            )
    except Exception:
        log.exception("failed to audit a break-glass request")
        raise
    telemetry.break_glass.add(1, {"event": "access"})
    return acting
