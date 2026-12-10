"""Action executor: the only component that turns an approved request into a business change (doc 03 §5).

* Consumes ``action.execute.v1`` from the ``action-execution`` queue (FIFO per approval request).
* Executes exactly once: the request must still be ``APPROVED`` (re-read under lock), the result rows carry a
  unique ``approval_request_id``, and ``APPROVED → EXECUTED`` is a conditional update in the same transaction.
* A deterministic business failure (e.g. the machine was archived) marks ``EXECUTION_FAILED`` immediately.
  Transient failures are retried by the bus; when it gives up, the dead-letter hook marks ``EXECUTION_FAILED``.
  A person with approval rights can retry from there (audited).
* Also runs the expiry timer for pending approvals.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import uuid
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from factorypulse.bus import Consumer, make_consumer
from factorypulse.bus.postgres import PgConsumer, PoisonMessageError, publish
from factorypulse.core import telemetry
from factorypulse.core.config import Settings
from factorypulse.db.models import ApprovalRequest, Incident, Machine, MachineShutdown
from factorypulse.domain import production, supply
from factorypulse.domain.approvals import (
    AdjustmentPayload,
    PurchasePayload,
    SchedulePayload,
    ShutdownPayload,
    WorkOrderPayload,
)
from factorypulse.domain.maintenance import insert_work_order
from factorypulse.events.models import ActionExecute, ActionExecuted, CloudEvent

log = logging.getLogger(__name__)
QUEUE = "action-execution"
SOURCE = "/factorypulse/action-executor"
EXPIRY_SWEEP_S = 30.0


class ExecutionError(Exception):
    """A deterministic failure: retrying will not help."""


async def _audit(
    session: AsyncSession, org: uuid.UUID, action: str, rtype: str, rid: uuid.UUID, **details: Any
) -> None:
    await session.execute(
        text("""INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                    details) VALUES (:org, 'SYSTEM', :action, :rtype, :rid, :outcome, CAST(:details AS jsonb))"""),
        {
            "org": org,
            "action": action,
            "rtype": rtype,
            "rid": rid,
            "outcome": "ERROR" if action.endswith("_failed") else "SUCCESS",
            "details": json.dumps(details, default=str),
        },
    )


async def _machine(session: AsyncSession, machine_id: uuid.UUID) -> Machine:
    machine = await session.get(Machine, machine_id)
    if machine is None:
        raise ExecutionError("machine not found")
    if machine.archived_at is not None:
        raise ExecutionError("machine is archived")
    return machine


async def _mitigating(session: AsyncSession, incident_id: uuid.UUID | None, org: uuid.UUID, reason: str) -> None:
    if incident_id is None:
        return
    incident = await session.get(Incident, incident_id)
    if incident is not None and incident.status in ("OPEN", "INVESTIGATING"):
        before = incident.status
        incident.status = "MITIGATING"
        incident.version += 1
        await session.flush()
        await _audit(
            session,
            org,
            "incident.update",
            "incident",
            incident.id,
            status={"from": before, "to": "MITIGATING"},
            reason=reason,
        )


async def _execute_work_order(session: AsyncSession, req: ApprovalRequest) -> dict[str, str]:
    payload = WorkOrderPayload.model_validate(req.payload)
    machine = await _machine(session, payload.machine_id)
    wo = await insert_work_order(
        session,
        org_id=req.organization_id,
        machine=machine,
        payload=payload,
        status="APPROVED",
        incident_id=req.incident_id,
        approval_request_id=req.id,
        actor_id=None,
    )
    await _audit(
        session,
        req.organization_id,
        "work_order.create",
        "maintenance_work_order",
        wo.id,
        wo_number=wo.wo_number,
        approval_request_id=req.id,
    )
    await _mitigating(session, req.incident_id, req.organization_id, f"work order {wo.wo_number}")
    return {"type": "maintenance_work_order", "id": str(wo.id), "number": wo.wo_number}


async def _execute_shutdown(session: AsyncSession, req: ApprovalRequest) -> dict[str, str]:
    payload = ShutdownPayload.model_validate(req.payload)
    machine = await _machine(session, payload.machine_id)
    record = MachineShutdown(
        organization_id=req.organization_id,
        machine_id=machine.id,
        incident_id=req.incident_id,
        approval_request_id=req.id,
        reason=payload.reason,
        scope_path=machine.scope_path,
    )
    session.add(record)
    await session.flush()
    await _audit(
        session,
        req.organization_id,
        "machine_shutdown.order",
        "machine_shutdown",
        record.id,
        machine_id=machine.id,
        approval_request_id=req.id,
    )
    await _mitigating(session, req.incident_id, req.organization_id, "machine shutdown ordered")
    return {"type": "machine_shutdown", "id": str(record.id)}


async def _execute_schedule(session: AsyncSession, req: ApprovalRequest) -> dict[str, str]:
    try:
        ref = await production.execute_schedule_change(session, req, SchedulePayload.model_validate(req.payload))
    except production.ScheduleExecutionError as exc:
        raise ExecutionError(str(exc)) from exc
    await _mitigating(session, req.incident_id, req.organization_id, "schedule change executed")
    return ref


async def _execute_purchase(session: AsyncSession, req: ApprovalRequest) -> dict[str, str]:
    try:
        ref = await supply.execute_purchase(session, req, PurchasePayload.model_validate(req.payload))
    except supply.StockError as exc:
        raise ExecutionError(str(exc)) from exc
    await _mitigating(session, req.incident_id, req.organization_id, f"purchase order {ref.get('number', '')}")
    return ref


async def _execute_adjustment(session: AsyncSession, req: ApprovalRequest) -> dict[str, str]:
    try:
        return await supply.execute_adjustment(session, req, AdjustmentPayload.model_validate(req.payload))
    except supply.StockError as exc:
        raise ExecutionError(str(exc)) from exc


HANDLERS = {
    "MAINTENANCE_WORK_ORDER": _execute_work_order,
    "MACHINE_SHUTDOWN": _execute_shutdown,
    "SCHEDULE_CHANGE": _execute_schedule,
    "PURCHASE_REQUEST": _execute_purchase,
    "INVENTORY_ADJUSTMENT": _execute_adjustment,
}


async def _settle(
    session: AsyncSession,
    req: ApprovalRequest,
    outcome: str,
    result: dict[str, Any],
    ref: dict[str, str] | None,
    error: str | None,
) -> None:
    updated = await session.execute(
        text("""
            UPDATE approval_requests SET status = :status, execution_result = CAST(:result AS jsonb),
                executed_at = CASE WHEN :executed THEN now() END,
                execution_attempts = execution_attempts + 1, version = version + 1, updated_at = now()
            WHERE id = :id AND status = 'APPROVED'
        """),
        {"status": outcome, "executed": outcome == "EXECUTED", "result": json.dumps(result, default=str), "id": req.id},
    )
    if getattr(updated, "rowcount", 0) != 1:
        raise RuntimeError("approval request changed during execution")  # roll back; the bus retries
    await _audit(
        session,
        req.organization_id,
        "approval.execute" if outcome == "EXECUTED" else "approval.execute_failed",
        "approval_request",
        req.id,
        **result,
    )
    await publish(
        session,
        "action-events",
        CloudEvent.wrap(
            ActionExecuted(approval_request_id=req.id, outcome=outcome, result_ref=ref, error=error),
            type="com.factorypulse.action.executed.v1",
            source=SOURCE,
            orgid=req.organization_id,
            subject=f"approvals/{req.id}",
        ),
        key=f"approval:{req.id}",
    )


async def handle_execute(session: AsyncSession, event: CloudEvent) -> None:
    if event.type != "com.factorypulse.action.execute.v1":
        raise PoisonMessageError(f"unexpected event type {event.type}")
    msg = ActionExecute.model_validate(event.data)
    req = (
        await session.execute(
            select(ApprovalRequest).where(ApprovalRequest.id == msg.approval_request_id).with_for_update()
        )
    ).scalar_one_or_none()
    if req is None:
        raise PoisonMessageError(f"approval request {msg.approval_request_id} not found")
    if req.status != "APPROVED":
        log.info("skipping execution", extra={"approval_request_id": str(req.id), "status": req.status})
        return  # already executed, or no longer approved: redelivery is a no-op
    handler = HANDLERS.get(req.action_type)
    if handler is None:
        raise PoisonMessageError(f"no executor for {req.action_type}")
    with telemetry.span(
        f"action.execute {req.action_type}",
        attributes={"factorypulse.approval_request_id": str(req.id), "factorypulse.action_type": req.action_type},
    ) as span:
        try:
            async with session.begin_nested():
                ref = await handler(session, req)
        except ExecutionError as exc:
            telemetry.mark_error(span, str(exc))
            telemetry.actions_executed.add(1, {"action_type": req.action_type, "outcome": "EXECUTION_FAILED"})
            await _settle(session, req, "EXECUTION_FAILED", {"error": str(exc)}, None, str(exc))
            return
        for k, v in ref.items():
            span.set_attribute(f"factorypulse.result.{k}", v)
        telemetry.actions_executed.add(1, {"action_type": req.action_type, "outcome": "EXECUTED"})
        await _settle(session, req, "EXECUTED", {"result_ref": ref}, ref, None)


async def on_dead(session: AsyncSession, event: CloudEvent, error: str) -> None:
    msg = ActionExecute.model_validate(event.data)
    req = (
        await session.execute(
            select(ApprovalRequest).where(ApprovalRequest.id == msg.approval_request_id).with_for_update()
        )
    ).scalar_one_or_none()
    if req is not None and req.status == "APPROVED":
        await _settle(session, req, "EXECUTION_FAILED", {"error": error[:500], "gave_up": True}, None, error[:500])


async def expire_approvals(sessionmaker: async_sessionmaker[AsyncSession]) -> int:
    async with sessionmaker() as session, session.begin():
        n: int = (await session.execute(text("SELECT approvals_expire()"))).scalar_one()
    return n


class ExecutorService:
    def __init__(self, sessionmaker: async_sessionmaker[AsyncSession], settings: Settings | None = None) -> None:
        self.sessionmaker = sessionmaker
        self.consumer: Consumer = (
            make_consumer(settings, sessionmaker, QUEUE, handle_execute, on_dead=on_dead)
            if settings is not None
            else PgConsumer(sessionmaker, QUEUE, handle_execute, on_dead=on_dead)
        )

    async def _expiry_loop(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                n = await expire_approvals(self.sessionmaker)
                if n:
                    log.info("approvals expired", extra={"count": n})
            except Exception:
                log.exception("approval expiry sweep failed")
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=EXPIRY_SWEEP_S)

    async def run(self, stop: asyncio.Event) -> None:
        await asyncio.gather(self.consumer.run(stop), self._expiry_loop(stop))
