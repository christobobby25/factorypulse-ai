"""Live updates over Server-Sent Events (doc 05 §1): ``GET /api/v1/stream?topics=…``.

Each connection polls the database every ``POLL_S`` inside a tenant transaction with the caller's scope
filters, so a stream can only ever carry rows the caller could fetch through the REST API. Rows are found by
``updated_at`` with a small overlap window (so commits that land just behind the cursor are not missed) and
de-duplicated per connection. The stream ends when the access token expires (``event: reauth``); the client
reconnects with a fresh token. The token travels in the ``Authorization`` header (fetch streaming), never in
the URL.

Polling keeps the local stack simple and RLS-safe. At larger scale a ``LISTEN/NOTIFY`` (or Web PubSub) fan-out
replaces it behind the same endpoint (M9).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.api.deps import bearer, get_db
from factorypulse.authz.engine import Principal
from factorypulse.core.db import Database
from factorypulse.core.errors import ForbiddenError, UnauthorizedError, ValidationProblem
from factorypulse.db.models import AgentRun, ApprovalRequest, Incident, Machine, MachineState, WorkOrder
from factorypulse.domain.common import scope_filter
from factorypulse.domain.context import load_principal

router = APIRouter(tags=["live"])
POLL_S = 2.0
HEARTBEAT_S = 15.0
OVERLAP = timedelta(seconds=5)
MAX_ROWS = 500


def _machine_state(p: Principal) -> Select[Any]:
    stmt: Select[Any] = select(  # type: ignore[assignment]
        MachineState, Machine.asset_tag, Machine.name, Machine.line_id
    ).join(Machine, Machine.id == MachineState.machine_id)
    pred = scope_filter(Machine.scope_path, p.allowed_paths("telemetry:read"))
    return stmt.where(pred) if pred is not None else stmt


def _scoped(model: Any, permission: str, ancestors: bool = False) -> Callable[[Principal], Select[Any]]:
    def build(p: Principal) -> Select[Any]:
        stmt = select(model)
        pred = scope_filter(model.scope_path, p.allowed_paths(permission), include_ancestors=ancestors)
        return stmt.where(pred) if pred is not None else stmt

    return build


TOPICS: dict[str, tuple[str, Callable[[Principal], Select[Any]], Any, Callable[[Any], dict[str, Any]]]] = {
    # topic: (permission, query builder, updated_at column, row → payload)
    "machine_state": (
        "telemetry:read",
        _machine_state,
        MachineState.updated_at,
        lambda r: {
            "machine_id": r[0].machine_id,
            "asset_tag": r[1],
            "name": r[2],
            "line_id": r[3],
            "state": r[0].state,
            "health_score": r[0].health_score,
            "active_anomalies": r[0].active_anomalies,
            "last_readings": r[0].last_readings,
            "last_error_code": r[0].last_error_code,
            "observed_at": r[0].observed_at,
            "updated_at": r[0].updated_at,
        },
    ),
    "incidents": (
        "incident:read",
        _scoped(Incident, "incident:read", ancestors=True),
        Incident.updated_at,
        lambda r: {
            k: getattr(r[0], k)
            for k in (
                "id",
                "title",
                "status",
                "severity",
                "factory_id",
                "line_id",
                "anomaly_count",
                "updated_at",
                "version",
            )
        },
    ),
    "approvals": (
        "approval_request:read",
        _scoped(ApprovalRequest, "approval_request:read"),
        ApprovalRequest.updated_at,
        lambda r: {
            k: getattr(r[0], k)
            for k in ("id", "title", "status", "action_type", "risk_level", "incident_id", "updated_at", "version")
        },
    ),
    "agent_runs": (
        "agent_run:read",
        _scoped(AgentRun, "agent_run:read", ancestors=True),
        AgentRun.updated_at,
        lambda r: {
            k: getattr(r[0], k)
            for k in ("id", "agent_key", "status", "incident_id", "step_count", "updated_at", "version")
        },
    ),
    "work_orders": (
        "maintenance_work_order:read",
        _scoped(WorkOrder, "maintenance_work_order:read"),
        WorkOrder.updated_at,
        lambda r: {
            k: getattr(r[0], k)
            for k in ("id", "wo_number", "status", "machine_id", "incident_id", "priority", "updated_at", "version")
        },
    ),
}


def _sse(event: str, data: Any) -> bytes:
    return f"event: {event}\ndata: {json.dumps(jsonable_encoder(data), separators=(',', ':'))}\n\n".encode()


async def _poll(
    session: AsyncSession, principal: Principal, topics: list[str], cursor: datetime, seen: dict[tuple[str, Any], Any]
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for topic in topics:
        _, build, updated_col, render = TOPICS[topic]
        rows = (
            await session.execute(
                build(principal).where(updated_col > cursor - OVERLAP).order_by(updated_col).limit(MAX_ROWS)
            )
        ).all()
        fresh = []
        for row in rows:
            item = render(row)
            key = (topic, item.get("id") or item.get("machine_id"))
            if seen.get(key) == item["updated_at"]:
                continue
            seen[key] = item["updated_at"]
            fresh.append(item)
        if fresh:
            out[topic] = fresh
    return out


@router.get("/stream", response_class=StreamingResponse)
async def stream(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    db: Annotated[Database, Depends(get_db)],
    topics: Annotated[str, Query(max_length=200)] = "machine_state,incidents,approvals,agent_runs,work_orders",
) -> StreamingResponse:
    if credentials is None:
        raise UnauthorizedError("Bearer token required")
    claims = request.app.state.token_validator.validate(credentials.credentials)
    async with db.sessionmaker() as session, session.begin():
        principal = await load_principal(session, claims.oid)
        start: datetime = (await session.execute(select(func.now()))).scalar_one()
    requested = [t.strip() for t in topics.split(",") if t.strip()]
    unknown = sorted(set(requested) - TOPICS.keys())
    if unknown:
        raise ValidationProblem(f"Unknown topics: {unknown}")
    allowed = [t for t in requested if principal.has_anywhere(TOPICS[t][0])]
    if not allowed:
        raise ForbiddenError("None of the requested topics is readable")
    expires_at = float(claims.raw.get("exp", time.time() + 3600))

    async def events() -> AsyncIterator[bytes]:
        cursor = start
        seen: dict[tuple[str, Any], Any] = {}
        last_beat = time.monotonic()
        yield _sse("ready", {"topics": allowed, "poll_seconds": POLL_S})
        while True:
            if await request.is_disconnected():
                return
            if time.time() >= expires_at:
                yield _sse("reauth", {"reason": "token expired"})
                return
            async with db.transaction(org_id=principal.org_id, user_id=principal.user_id) as session:
                now: datetime = (await session.execute(select(func.now()))).scalar_one()
                batches = await _poll(session, principal, allowed, cursor, seen)
            for topic, items in batches.items():
                yield _sse(topic, items)
            cursor = now
            horizon = cursor - OVERLAP * 2
            for key in [k for k, v in seen.items() if v < horizon]:
                del seen[key]
            if time.monotonic() - last_beat > HEARTBEAT_S:
                last_beat = time.monotonic()
                yield b": keep-alive\n\n"
            await asyncio.sleep(POLL_S)

    return StreamingResponse(
        events(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
