"""Audit log writer. Rows are hash-chained per organization by a database trigger and are append-only for the
application role (no UPDATE/DELETE grants)."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from factorypulse.authz.engine import ActorType
from factorypulse.core import telemetry
from factorypulse.db.models import AuditEvent
from factorypulse.domain.context import Ctx

log = logging.getLogger(__name__)


def _actor_type(ctx: Ctx) -> str:
    return ActorType.PLATFORM_ADMIN if ctx.principal.is_platform_admin else ctx.principal.actor_type


async def record(
    ctx: Ctx,
    action: str,
    resource_type: str,
    resource_id: uuid.UUID | None,
    *,
    outcome: str = "SUCCESS",
    details: dict[str, Any] | None = None,
    org_id: uuid.UUID | None = None,
) -> None:
    """Append an audit event inside the caller's transaction (commits or rolls back with the change)."""
    ctx.session.add(
        AuditEvent(
            organization_id=org_id or ctx.org_id,
            actor_type=_actor_type(ctx),
            actor_id=ctx.principal.user_id,
            action=action,
            resource_type=resource_type,
            resource_id=resource_id,
            outcome=outcome,
            details=details or {},
            request_id=ctx.request_id,
            trace_id=ctx.trace_id,
        )
    )
    await ctx.session.flush()


async def record_denial(ctx: Ctx, permission: str, resource_type: str, resource_id: uuid.UUID | None) -> None:
    """Record an authorization denial in its own transaction, so it survives the request's rollback."""
    telemetry.authz_denied.add(1, {"permission": permission})
    try:
        async with ctx.db.transaction(org_id=ctx.org_id, user_id=ctx.principal.user_id) as session:
            session.add(
                AuditEvent(
                    organization_id=ctx.org_id,
                    actor_type=_actor_type(ctx),
                    actor_id=ctx.principal.user_id,
                    action=permission,
                    resource_type=resource_type,
                    resource_id=resource_id,
                    outcome="DENIED",
                    details={},
                    request_id=ctx.request_id,
                    trace_id=ctx.trace_id,
                )
            )
    except Exception:  # an audit failure must not mask the original denial
        log.exception("failed to record authorization denial")
