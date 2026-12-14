"""In-app notifications (M9, doc 05 §2.1a): who is told what, and the inbox API.

The ``notifications`` consumer subscribes to ``incidents``, ``approval-events`` and ``action-events`` (doc 04 §3)
and writes one row per recipient. Recipients are resolved when the event is handled, from the organization's
active users and their unexpired role assignments, with the same scope rule as the authorization engine:

* **Incident opened or escalated to HIGH/CRITICAL** → holders of ``incident:update`` over the incident's scope.
  One notification per user, incident and severity, so routine updates are silent.
* **Approval requested** → holders of the action's approve permission over its scope, except the requester and
  the initiating user (who may not decide it anyway: separation of duties).
* **Approval decided** (approved or rejected; a first of two approvals is not a decision) → the requester and
  the initiating user, except the decider.
* **Action executed or failed** → the requester, the initiating user and the deciders.

Notifications carry titles and links, never business payloads beyond what the recipient may already read; the
link target re-checks access. Email, Teams or push delivery would subscribe to the same rows (not built: zero cost).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.authz.catalog import get_catalog
from factorypulse.authz.engine import covers
from factorypulse.core import telemetry
from factorypulse.core.ids import uuid7
from factorypulse.domain.common import decode_cursor, encode_cursor
from factorypulse.domain.context import Ctx
from factorypulse.events.models import ActionExecuted, ApprovalDecided, ApprovalRequested, CloudEvent, IncidentChanged

log = logging.getLogger(__name__)
QUEUE = "notifications"
NOTIFY_SEVERITIES = ("HIGH", "CRITICAL")
SEVERITY_RANK = {"INFO": 0, "LOW": 1, "MEDIUM": 2, "HIGH": 3, "CRITICAL": 4}
# Approve permission per action type (mirrors domain.approvals.ACTIONS without importing the API layer).
APPROVE_PERMISSION = {
    "MAINTENANCE_WORK_ORDER": "maintenance_work_order:approve",
    "MACHINE_SHUTDOWN": "machine_shutdown:approve",
    "SCHEDULE_CHANGE": "production_schedule:approve",
    "PURCHASE_REQUEST": "purchase_order:approve",
    "INVENTORY_ADJUSTMENT": "inventory_adjustment:approve",
}


# ------------------------------------------------------------------ recipients


async def holders(session: AsyncSession, permission: str, target_path: str) -> set[uuid.UUID]:
    """Active users of the current tenant who hold ``permission`` over ``target_path`` through a role."""
    catalog = get_catalog()
    roles = {key for key, role in catalog.roles.items() if permission in role.permissions}
    if not roles:
        return set()
    rows = await session.execute(
        text("""SELECT ra.user_id, ra.role_key, ra.scope_path::text AS path
                FROM role_assignments ra JOIN users u ON u.id = ra.user_id
                WHERE u.status = 'ACTIVE' AND ra.role_key = ANY(:roles)
                  AND (ra.expires_at IS NULL OR ra.expires_at > now())"""),
        {"roles": sorted(roles)},
    )
    return {r.user_id for r in rows if covers(r.path, target_path)}


async def _active_users(session: AsyncSession, ids: set[uuid.UUID]) -> set[uuid.UUID]:
    if not ids:
        return set()
    rows = await session.execute(
        text("SELECT id FROM users WHERE id = ANY(:ids) AND status = 'ACTIVE'"), {"ids": list(ids)}
    )
    return {r.id for r in rows}


async def notify(
    session: AsyncSession,
    org_id: uuid.UUID,
    users: set[uuid.UUID],
    *,
    kind: str,
    title: str,
    event_id: uuid.UUID,
    severity: str | None = None,
    body: str | None = None,
    link: str | None = None,
    resource_type: str | None = None,
    resource_id: uuid.UUID | None = None,
) -> int:
    """Insert one notification per user; idempotent per (user, event, kind). Returns the rows written."""
    written = 0
    for user_id in sorted(users):
        result = await session.execute(
            text("""INSERT INTO notifications (id, organization_id, user_id, kind, severity, title, body, link,
                                               resource_type, resource_id, event_id)
                    VALUES (:id, :org, :user, :kind, :severity, :title, :body, :link, :rtype, :rid, :event)
                    ON CONFLICT (user_id, event_id, kind) DO NOTHING"""),
            {
                "id": uuid7(),
                "org": org_id,
                "user": user_id,
                "kind": kind,
                "severity": severity,
                "title": title[:300],
                "body": body,
                "link": link,
                "rtype": resource_type,
                "rid": resource_id,
                "event": event_id,
            },
        )
        written += getattr(result, "rowcount", 0) or 0
    if written:
        telemetry.notifications_sent.add(written, {"kind": kind})
    return written


# ------------------------------------------------------------------ consumer


async def handle_event(session: AsyncSession, event: CloudEvent) -> None:
    """``notifications`` queue handler. Unknown event types are ignored (topics may carry more types later)."""
    t = event.type
    if t in ("com.factorypulse.incident.opened.v1", "com.factorypulse.incident.updated.v1"):
        await _incident(session, event, IncidentChanged.model_validate(event.data))
    elif t == "com.factorypulse.approval.requested.v1":
        await _approval_requested(session, event, ApprovalRequested.model_validate(event.data))
    elif t == "com.factorypulse.approval.decided.v1":
        await _approval_decided(session, event, ApprovalDecided.model_validate(event.data))
    elif t == "com.factorypulse.action.executed.v1":
        await _action_executed(session, event, ActionExecuted.model_validate(event.data))


async def _incident(session: AsyncSession, event: CloudEvent, data: IncidentChanged) -> None:
    severity = str(data.severity)
    if severity not in NOTIFY_SEVERITIES or data.status == "RESOLVED":
        return
    row = (
        await session.execute(
            text("SELECT scope_path::text AS path, category FROM incidents WHERE id = :id"), {"id": data.incident_id}
        )
    ).first()
    if row is None:
        return
    users = await holders(session, "incident:update", row.path)
    if not users:
        return
    # Once per user, incident and severity: an update that does not raise the severity is not news.
    told = await session.execute(
        text("""SELECT user_id, max(CASE severity WHEN 'CRITICAL' THEN 4 WHEN 'HIGH' THEN 3 ELSE 0 END) AS rank
                FROM notifications WHERE resource_type = 'incident' AND resource_id = :id GROUP BY user_id"""),
        {"id": data.incident_id},
    )
    already = {r.user_id: r.rank for r in told}
    users = {u for u in users if already.get(u, -1) < SEVERITY_RANK[severity]}
    verb = "opened" if event.type.endswith("opened.v1") else "escalated"
    await notify(
        session,
        event.orgid,
        users,
        kind="INCIDENT",
        severity=severity,
        title=f"{severity.title()} {str(row.category).lower()} incident {verb}: {data.title}",
        link=f"/incidents/{data.incident_id}",
        resource_type="incident",
        resource_id=data.incident_id,
        event_id=event.id,
    )


async def _approval(session: AsyncSession, approval_id: uuid.UUID) -> Any:
    return (
        await session.execute(
            text("""SELECT id, title, action_type, scope_path::text AS path, status, requested_by_user_id,
                           initiating_user_id
                    FROM approval_requests WHERE id = :id"""),
            {"id": approval_id},
        )
    ).first()


async def _approval_requested(session: AsyncSession, event: CloudEvent, data: ApprovalRequested) -> None:
    row = await _approval(session, data.approval_request_id)
    permission = APPROVE_PERMISSION.get(data.action_type)
    if row is None or permission is None:
        return
    users = await holders(session, permission, row.path)
    users -= {row.requested_by_user_id, row.initiating_user_id}
    origin = "Proposed by an agent" if data.proposed_by_agent_run_id else "Requested"
    await notify(
        session,
        event.orgid,
        users,
        kind="APPROVAL_REQUESTED",
        severity=str(data.risk_level),
        title=f"Approval needed: {row.title}",
        body=f"{origin}; expires {data.expires_at:%Y-%m-%d %H:%M} UTC.",
        link=f"/approvals/{row.id}",
        resource_type="approval_request",
        resource_id=row.id,
        event_id=event.id,
    )


async def _approval_decided(session: AsyncSession, event: CloudEvent, data: ApprovalDecided) -> None:
    if data.status_after not in ("APPROVED", "REJECTED"):
        return  # e.g. the first of two required approvals
    row = await _approval(session, data.approval_request_id)
    if row is None:
        return
    users = await _active_users(session, {u for u in (row.requested_by_user_id, row.initiating_user_id) if u})
    users.discard(data.decided_by_user_id)
    await notify(
        session,
        event.orgid,
        users,
        kind="APPROVAL_DECIDED",
        severity="INFO" if data.status_after == "APPROVED" else "MEDIUM",
        title=f"{data.status_after.title()}: {row.title}",
        link=f"/approvals/{row.id}",
        resource_type="approval_request",
        resource_id=row.id,
        event_id=event.id,
    )


async def _action_executed(session: AsyncSession, event: CloudEvent, data: ActionExecuted) -> None:
    row = await _approval(session, data.approval_request_id)
    if row is None:
        return
    deciders = await session.execute(
        text("SELECT decided_by_user_id FROM approval_decisions WHERE approval_request_id = :id"), {"id": row.id}
    )
    ids = {row.requested_by_user_id, row.initiating_user_id, *(r.decided_by_user_id for r in deciders)}
    users = await _active_users(session, {u for u in ids if u})
    failed = data.outcome == "EXECUTION_FAILED"
    await notify(
        session,
        event.orgid,
        users,
        kind="ACTION_FAILED" if failed else "ACTION_EXECUTED",
        severity="HIGH" if failed else "INFO",
        title=f"{'Execution failed' if failed else 'Executed'}: {row.title}",
        body=data.error[:500] if failed and data.error else None,
        link=f"/approvals/{row.id}",
        resource_type="approval_request",
        resource_id=row.id,
        event_id=event.id,
    )


# ------------------------------------------------------------------ inbox API


class NotificationOut(BaseModel):
    id: uuid.UUID
    kind: str
    severity: str | None
    title: str
    body: str | None
    link: str | None
    resource_type: str | None
    resource_id: uuid.UUID | None
    created_at: datetime
    read_at: datetime | None


class NotificationPage(BaseModel):
    items: list[NotificationOut]
    next_cursor: str | None
    unread: int


class MarkRead(BaseModel):
    ids: list[uuid.UUID] | None = None  # None = all


async def unread_count(ctx: Ctx) -> int:
    n = await ctx.session.scalar(
        text("SELECT count(*) FROM notifications WHERE user_id = :u AND read_at IS NULL"),
        {"u": ctx.principal.user_id},
    )
    return int(n or 0)


async def list_notifications(ctx: Ctx, unread_only: bool, cursor: str | None, limit: int) -> NotificationPage:
    """The caller's own inbox, newest first. Needs no permission: every user may read what was sent to them."""
    limit = max(1, min(limit, 100))
    rows = (
        (
            await ctx.session.execute(
                text("""SELECT id, kind, severity, title, body, link, resource_type, resource_id, created_at, read_at
                        FROM notifications
                        WHERE user_id = :u AND (NOT :unread OR read_at IS NULL)
                          AND (CAST(:cursor AS uuid) IS NULL OR id < CAST(:cursor AS uuid))
                        ORDER BY id DESC LIMIT :limit"""),
                {
                    "u": ctx.principal.user_id,
                    "unread": unread_only,
                    "cursor": decode_cursor(cursor) if cursor else None,
                    "limit": limit + 1,
                },
            )
        )
        .mappings()
        .all()
    )
    items = [NotificationOut(**r) for r in rows[:limit]]
    more = len(rows) > limit
    return NotificationPage(
        items=items, next_cursor=encode_cursor(items[-1].id) if more else None, unread=await unread_count(ctx)
    )


async def mark_read(ctx: Ctx, data: MarkRead) -> int:
    result = await ctx.session.execute(
        text("""UPDATE notifications SET read_at = now()
                WHERE user_id = :u AND read_at IS NULL AND (CAST(:ids AS uuid[]) IS NULL OR id = ANY(:ids))"""),
        {"u": ctx.principal.user_id, "ids": data.ids},
    )
    return getattr(result, "rowcount", 0) or 0
