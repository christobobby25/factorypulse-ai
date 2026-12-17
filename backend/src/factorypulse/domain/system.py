"""System monitoring (M8, doc 05 §2.8): platform health as one tenant may see it, and tenant-scoped activity KPIs.

What a tenant sees:

* **Its own data:** queue backlogs and dead letters of its messages (``bus_queue_stats``, ``bus_dead_letters``),
  telemetry freshness of its machines, its agent runs, and its activity counts. All of it is read under RLS.
* **Shared services:** whether each worker kind is alive (``worker_heartbeats``: service name, host, last seen;
  no tenant data), the database round trip, and which backends are configured.

Event Hubs consumer lag is not read directly (that needs the checkpoint store and the hub's partition properties).
Telemetry freshness, meaning the newest reading the stream processor has applied to ``machine_state``, stands in
for it, because a lagging processor shows up there first.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import text

from factorypulse.authz.engine import org_path
from factorypulse.core import telemetry
from factorypulse.core.config import get_settings
from factorypulse.core.errors import ConflictError, NotFoundError
from factorypulse.domain import audit
from factorypulse.domain.common import require
from factorypulse.domain.context import Ctx

WORKER_KINDS = ("stream-processor", "ts-sink", "correlator", "agent", "executor", "simulator")
HEARTBEAT_STALE_S = 90
REPORTING_WINDOW = timedelta(minutes=5)
AGENT_FAILURES = ("FAILED", "TIMED_OUT", "BUDGET_EXCEEDED")
Status = Literal["ok", "degraded", "down", "idle"]


class WorkerStatus(BaseModel):
    worker: str
    status: Literal["up", "stale", "not_seen"]
    instances: int
    last_seen_at: datetime | None
    started_at: datetime | None


class QueueStatus(BaseModel):
    queue: str
    pending: int
    dead: int
    oldest_pending_s: float | None
    done_last_hour: int


class DeadLetter(BaseModel):
    seq: int
    queue: str
    type: str
    attempts: int
    last_error: str | None
    created_at: datetime


class Pipeline(BaseModel):
    machines: int
    reporting: int
    last_observed_at: datetime | None
    freshness_s: float | None


class AgentHealth(BaseModel):
    runs_24h: int
    failed_24h: int
    failure_rate: float | None
    queued: int
    oldest_queued_s: float | None


class Component(BaseModel):
    name: str
    status: Status
    detail: str


class SystemHealth(BaseModel):
    status: Status
    checked_at: datetime
    components: list[Component]
    database_ms: float
    event_bus: str
    timeseries_backend: str
    workers: list[WorkerStatus]
    queues: list[QueueStatus] | None  # None: Azure Service Bus holds the queues (see Azure Monitor)
    dead_letters: list[DeadLetter]
    pipeline: Pipeline
    agents: AgentHealth


class HourPoint(BaseModel):
    hour: datetime
    readings: int
    anomalies: int
    incidents: int
    agent_runs: int
    approvals_decided: int


class MetricsSummary(BaseModel):
    start: datetime
    end: datetime
    readings: int
    anomalies: int
    incidents_opened: int
    incidents_resolved: int
    agent_runs: int
    agent_failures: int
    agent_tokens: int
    agent_cost_usd: float
    approvals_requested: int
    approvals_decided: int
    actions_executed: int
    audit_events: int
    denied_requests: int
    simulator_runs: int
    hourly: list[HourPoint]


async def _workers(ctx: Ctx, now: datetime) -> list[WorkerStatus]:
    rows = (
        await ctx.session.execute(
            text("""SELECT worker, count(*) AS n, max(last_seen_at) AS last_seen, min(started_at) AS started
                    FROM worker_heartbeats GROUP BY worker""")
        )
    ).mappings()
    seen = {r["worker"]: r for r in rows}
    out = []
    for kind in WORKER_KINDS:
        r = seen.get(kind)
        if r is None:
            out.append(WorkerStatus(worker=kind, status="not_seen", instances=0, last_seen_at=None, started_at=None))
            continue
        fresh = (now - r["last_seen"]).total_seconds() <= HEARTBEAT_STALE_S
        out.append(
            WorkerStatus(
                worker=kind,
                status="up" if fresh else "stale",
                instances=int(r["n"]),
                last_seen_at=r["last_seen"],
                started_at=r["started"],
            )
        )
    return out


async def health(ctx: Ctx) -> SystemHealth:
    await require(ctx, "system_monitoring:read", org_path(ctx.org_id), "system", None)
    settings = get_settings()
    t0 = time.perf_counter()
    now = await ctx.session.scalar(text("SELECT now()"))
    database_ms = round((time.perf_counter() - t0) * 1000, 1)
    assert isinstance(now, datetime)

    workers = await _workers(ctx, now)
    queues: list[QueueStatus] | None = None
    dead: list[DeadLetter] = []
    if settings.event_bus == "postgres":
        queues = [
            QueueStatus.model_validate(dict(r))
            for r in (await ctx.session.execute(text("SELECT * FROM bus_queue_stats() ORDER BY queue"))).mappings()
        ]
        dead = [
            DeadLetter.model_validate(dict(r))
            for r in (await ctx.session.execute(text("SELECT * FROM bus_dead_letters(20)"))).mappings()
        ]

    p = (
        (
            await ctx.session.execute(
                text("""SELECT (SELECT count(*) FROM machines WHERE archived_at IS NULL) AS machines,
                               count(*) FILTER (WHERE observed_at > now() - :win) AS reporting,
                               max(observed_at) AS last_observed
                        FROM machine_state"""),
                {"win": REPORTING_WINDOW},
            )
        )
        .mappings()
        .one()
    )
    pipeline = Pipeline(
        machines=int(p["machines"]),
        reporting=int(p["reporting"]),
        last_observed_at=p["last_observed"],
        freshness_s=round((now - p["last_observed"]).total_seconds(), 1) if p["last_observed"] else None,
    )
    a = (
        (
            await ctx.session.execute(
                text("""SELECT count(*) FILTER (WHERE queued_at > now() - interval '24 hours') AS runs,
                               count(*) FILTER (WHERE queued_at > now() - interval '24 hours'
                                                AND status = ANY(:failures)) AS failed,
                               count(*) FILTER (WHERE status = 'QUEUED') AS queued,
                               extract(epoch FROM now() - min(queued_at) FILTER (WHERE status = 'QUEUED')) AS oldest
                        FROM agent_runs WHERE parent_run_id IS NULL"""),
                {"failures": list(AGENT_FAILURES)},
            )
        )
        .mappings()
        .one()
    )
    agents = AgentHealth(
        runs_24h=int(a["runs"]),
        failed_24h=int(a["failed"]),
        failure_rate=round(a["failed"] / a["runs"], 4) if a["runs"] else None,
        queued=int(a["queued"]),
        oldest_queued_s=float(a["oldest"]) if a["oldest"] is not None else None,
    )

    components = _components(workers, queues, dead, pipeline, agents)
    worst: Status = "ok"
    for c in components:
        if c.status == "down":
            worst = "down"
        elif c.status == "degraded" and worst != "down":
            worst = "degraded"
    return SystemHealth(
        status=worst,
        checked_at=now,
        components=components,
        database_ms=database_ms,
        event_bus=settings.event_bus,
        timeseries_backend=settings.timeseries_backend,
        workers=workers,
        queues=queues,
        dead_letters=dead,
        pipeline=pipeline,
        agents=agents,
    )


def _components(
    workers: list[WorkerStatus],
    queues: list[QueueStatus] | None,
    dead: list[DeadLetter],
    pipeline: Pipeline,
    agents: AgentHealth,
) -> list[Component]:
    out = [Component(name="database", status="ok", detail="reachable")]
    down = [w.worker for w in workers if w.status != "up"]
    if not down:
        out.append(Component(name="workers", status="ok", detail="every worker kind is reporting"))
    else:
        status: Status = "down" if len(down) == len(workers) else "degraded"
        out.append(Component(name="workers", status=status, detail=f"not reporting: {', '.join(down)}"))
    if queues is not None:
        backlog = [q for q in queues if (q.oldest_pending_s or 0) > 300]
        dead_total = sum(q.dead for q in queues)
        if backlog:
            names = ", ".join(q.queue for q in backlog)
            out.append(Component(name="queues", status="degraded", detail=f"messages waiting over 5 min: {names}"))
        elif dead_total:
            out.append(Component(name="queues", status="degraded", detail=f"{dead_total} dead-lettered messages"))
        else:
            out.append(Component(name="queues", status="ok", detail="no backlog, no dead letters"))
    if pipeline.last_observed_at is None or pipeline.reporting == 0:
        out.append(Component(name="telemetry", status="idle", detail="no machine has reported in the last 5 min"))
    elif (pipeline.freshness_s or 0) > 120:
        out.append(
            Component(name="telemetry", status="degraded", detail=f"newest reading {pipeline.freshness_s:.0f} s old")
        )
    else:
        detail = f"{pipeline.reporting} of {pipeline.machines} machines reporting"
        out.append(Component(name="telemetry", status="ok", detail=detail))
    if agents.failure_rate is not None and agents.failure_rate > 0.2 and agents.failed_24h >= 3:
        detail = f"{agents.failed_24h} of {agents.runs_24h} runs failed in 24 h"
        out.append(Component(name="agents", status="degraded", detail=detail))
    elif (agents.oldest_queued_s or 0) > 600:
        out.append(Component(name="agents", status="degraded", detail="runs waiting over 10 min"))
    else:
        runs = f"{agents.runs_24h} run{'' if agents.runs_24h == 1 else 's'}"
        out.append(Component(name="agents", status="ok", detail=f"{runs} in 24 h"))
    return out


async def metrics_summary(ctx: Ctx, hours: int) -> MetricsSummary:
    await require(ctx, "system_monitoring:read", org_path(ctx.org_id), "system", None)
    end = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    start = end - timedelta(hours=hours)
    params: dict[str, Any] = {"start": start, "end": end}
    totals = (
        (
            await ctx.session.execute(
                text("""SELECT
                  (SELECT coalesce(sum(readings), 0) FROM ts_ingest_minute WHERE minute >= :start AND minute < :end)
                    AS readings,
                  (SELECT count(*) FROM machine_anomalies WHERE window_start >= :start AND window_start < :end)
                    AS anomalies,
                  (SELECT count(*) FROM incidents WHERE opened_at >= :start AND opened_at < :end) AS opened,
                  (SELECT count(*) FROM incidents WHERE resolved_at >= :start AND resolved_at < :end) AS resolved,
                  (SELECT count(*) FROM agent_runs WHERE queued_at >= :start AND queued_at < :end
                     AND parent_run_id IS NULL) AS runs,
                  (SELECT count(*) FROM agent_runs WHERE queued_at >= :start AND queued_at < :end
                     AND parent_run_id IS NULL AND status IN ('FAILED','TIMED_OUT','BUDGET_EXCEEDED')) AS failures,
                  (SELECT coalesce(sum(prompt_tokens + completion_tokens), 0) FROM agent_runs
                     WHERE queued_at >= :start AND queued_at < :end) AS tokens,
                  (SELECT coalesce(sum(cost_usd), 0) FROM agent_runs WHERE queued_at >= :start AND queued_at < :end)
                    AS cost,
                  (SELECT count(*) FROM approval_requests WHERE created_at >= :start AND created_at < :end)
                    AS requested,
                  (SELECT count(*) FROM approval_decisions WHERE decided_at >= :start AND decided_at < :end)
                    AS decided,
                  (SELECT count(*) FROM approval_requests WHERE executed_at >= :start AND executed_at < :end)
                    AS executed,
                  (SELECT count(*) FROM audit_events WHERE occurred_at >= :start AND occurred_at < :end) AS audit,
                  (SELECT count(*) FROM audit_events WHERE occurred_at >= :start AND occurred_at < :end
                     AND outcome = 'DENIED') AS denied,
                  (SELECT count(*) FROM simulator_runs WHERE queued_at >= :start AND queued_at < :end) AS sims"""),
                params,
            )
        )
        .mappings()
        .one()
    )
    hourly = (
        await ctx.session.execute(
            text("""
            WITH h AS (SELECT generate_series(CAST(:start AS timestamptz), CAST(:end AS timestamptz)
                                              - interval '1 hour', interval '1 hour') AS hour)
            SELECT h.hour,
              coalesce((SELECT sum(readings) FROM ts_ingest_minute
                         WHERE minute >= h.hour AND minute < h.hour + interval '1 hour'), 0)
                AS readings,
              (SELECT count(*) FROM machine_anomalies
                 WHERE window_start >= h.hour AND window_start < h.hour + interval '1 hour') AS anomalies,
              (SELECT count(*) FROM incidents WHERE opened_at >= h.hour AND opened_at < h.hour + interval '1 hour')
                AS incidents,
              (SELECT count(*) FROM agent_runs WHERE parent_run_id IS NULL
                 AND queued_at >= h.hour AND queued_at < h.hour + interval '1 hour') AS agent_runs,
              (SELECT count(*) FROM approval_decisions
                 WHERE decided_at >= h.hour AND decided_at < h.hour + interval '1 hour') AS approvals_decided
            FROM h ORDER BY h.hour"""),
            params,
        )
    ).mappings()
    return MetricsSummary(
        start=start,
        end=end,
        readings=int(totals["readings"]),
        anomalies=int(totals["anomalies"]),
        incidents_opened=int(totals["opened"]),
        incidents_resolved=int(totals["resolved"]),
        agent_runs=int(totals["runs"]),
        agent_failures=int(totals["failures"]),
        agent_tokens=int(totals["tokens"]),
        agent_cost_usd=float(totals["cost"]),
        approvals_requested=int(totals["requested"]),
        approvals_decided=int(totals["decided"]),
        actions_executed=int(totals["executed"]),
        audit_events=int(totals["audit"]),
        denied_requests=int(totals["denied"]),
        simulator_runs=int(totals["sims"]),
        hourly=[HourPoint.model_validate(dict(r)) for r in hourly],
    )


# ------------------------------------------------------------------ dead-letter triage (M9)

# Queues whose dead letters have their own recovery path, so a raw replay is refused.
REPLAY_ELSEWHERE = {
    "action-execution": "Retry the execution from the approval request instead (it re-checks the approval)",
}


class DeadLetterDetail(DeadLetter):
    message_key: str
    max_attempts: int
    replay_count: int
    envelope: dict[str, Any]
    replayable: bool
    replay_note: str | None


class DeadLetterResolution(BaseModel):
    seq: int
    queue: str
    action: Literal["REPLAY", "DISCARD"]


def _postgres_bus_only() -> None:
    if get_settings().event_bus != "postgres":
        raise ConflictError(
            "Dead letters live in Service Bus in this deployment: triage them there (Service Bus Explorer)"
        )


async def list_dead_letters(ctx: Ctx, queue: str | None, limit: int) -> list[DeadLetter]:
    await require(ctx, "system_monitoring:read", org_path(ctx.org_id), "dead_letter", None)
    _postgres_bus_only()
    rows = (await ctx.session.execute(text("SELECT * FROM bus_dead_letters(200)"))).mappings()
    out = [DeadLetter.model_validate(dict(r)) for r in rows if queue is None or r["queue"] == queue]
    return out[:limit]


async def get_dead_letter(ctx: Ctx, seq: int) -> DeadLetterDetail:
    await require(ctx, "system_monitoring:read", org_path(ctx.org_id), "dead_letter", None)
    _postgres_bus_only()
    row = (await ctx.session.execute(text("SELECT * FROM bus_dead_letter(:seq)"), {"seq": seq})).mappings().first()
    if row is None:
        raise NotFoundError("Dead letter not found")
    note = REPLAY_ELSEWHERE.get(row["queue"])
    return DeadLetterDetail.model_validate({**row, "replayable": note is None, "replay_note": note})


async def resolve_dead_letter(ctx: Ctx, seq: int, action: Literal["REPLAY", "DISCARD"]) -> DeadLetterResolution:
    """Replay (back to the queue with a fresh attempt budget) or discard (kept, never delivered). Audited.

    Consumers are idempotent (``processed_messages``, unique keys), so a replay of a message that partly took
    effect is safe. A replayed message may run after newer messages with the same key: handlers that depend on
    order re-read current state rather than trusting the message."""
    path = org_path(ctx.org_id)
    await require(ctx, "system_monitoring:execute", path, "dead_letter", None)
    _postgres_bus_only()
    detail = await get_dead_letter(ctx, seq)
    if action == "REPLAY" and not detail.replayable:
        raise ConflictError(detail.replay_note or "This message cannot be replayed")
    queue = await ctx.session.scalar(
        text("SELECT bus_dead_letter_resolve(:seq, :action, :user)"),
        {"seq": seq, "action": action, "user": ctx.principal.user_id},
    )
    if queue is None:  # resolved concurrently
        raise ConflictError("The message is no longer dead-lettered")
    telemetry.dead_letters_resolved.add(1, {"action": action.lower(), "queue": str(queue)})
    await audit.record(
        ctx,
        f"dead_letter.{action.lower()}",
        "dead_letter",
        None,
        details={
            "seq": seq,
            "queue": queue,
            "type": detail.type,
            "message_id": str(detail.envelope.get("id")),
            "attempts": detail.attempts,
            "last_error": (detail.last_error or "")[:300],
        },
    )
    return DeadLetterResolution(seq=seq, queue=str(queue), action=action)
