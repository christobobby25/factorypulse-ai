"""Agent latency (M10), measured from the runs the agent worker made for real incidents during a load run.

Local runs use the deterministic playbook model (zero cost, ADR-0007), so these numbers are the platform's own
overhead: queueing, the supervisor and specialists, tool calls against the large dataset (authorization, RLS and
audit included), persistence. A hosted model adds its own latency per model call; ``model_calls`` per run says
how many calls that would be.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg

from factorypulse.bench.queries import percentile
from factorypulse.core.config import Settings


def _stats(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "p50": round(percentile(values, 50), 3),
        "p95": round(percentile(values, 95), 3),
        "max": round(max(values), 3),
    }


def measure(dsn: str, since: datetime, until: datetime | None = None) -> dict[str, Any]:
    """Top-level runs queued in [since, until): ``until`` leaves out incidents raised after a load run ends (its
    fleet goes silent, which is an OFFLINE incident by design)."""
    window = (since, until or datetime.max.replace(tzinfo=since.tzinfo))
    with psycopg.connect(dsn) as conn:
        runs = conn.execute(
            """SELECT r.id, r.agent_key, r.status, extract(epoch FROM r.started_at - r.queued_at),
                      extract(epoch FROM r.ended_at - r.started_at), r.step_count,
                      extract(epoch FROM r.queued_at - i.created_at),
                      (SELECT count(*) FROM agent_steps s WHERE s.agent_run_id = r.id AND s.kind = 'MODEL_CALL'),
                      (SELECT count(*) FROM agent_runs c WHERE c.parent_run_id = r.id)
               FROM agent_runs r LEFT JOIN incidents i ON i.id = r.incident_id
               WHERE r.parent_run_id IS NULL AND r.queued_at >= %s AND r.queued_at < %s AND r.ended_at IS NOT NULL""",
            window,
        ).fetchall()
        tools = conn.execute(
            """SELECT s.tool_key, s.latency_ms FROM agent_steps s JOIN agent_runs r ON r.id = s.agent_run_id
               WHERE r.queued_at >= %s AND r.queued_at < %s AND s.kind = 'TOOL_CALL' AND s.latency_ms IS NOT NULL""",
            window,
        ).fetchall()
        proposals = conn.execute(
            """SELECT extract(epoch FROM a.created_at - i.created_at)
               FROM approval_requests a JOIN agent_runs r ON r.id = a.proposed_by_agent_run_id
               JOIN incidents i ON i.id = a.incident_id
               WHERE r.queued_at >= %s AND r.queued_at < %s""",
            window,
        ).fetchall()
    by_tool: dict[str, list[float]] = {}
    for key, ms in tools:
        by_tool.setdefault(key, []).append(float(ms))
    statuses: dict[str, int] = {}
    for r in runs:
        statuses[r[2]] = statuses.get(r[2], 0) + 1
    return {
        "since": since.isoformat(),
        "until": until.isoformat() if until else None,
        "summary": {
            "runs": len(runs),
            "statuses": statuses,
            "incident_to_queued_s": _stats([float(r[6]) for r in runs if r[6] is not None]),
            "queue_wait_s": _stats([float(r[3]) for r in runs if r[3] is not None]),
            "run_duration_s": _stats([float(r[4]) for r in runs if r[4] is not None]),
            "incident_to_proposal_s": _stats([float(p[0]) for p in proposals if p[0] is not None]),
            "steps_per_run": _stats([float(r[5]) for r in runs if r[5] is not None]),
            "model_calls_per_run": _stats([float(r[7]) for r in runs]),
            "specialists_per_run": _stats([float(r[8]) for r in runs]),
            "tool_call_ms": _stats([v for vs in by_tool.values() for v in vs]),
        },
        "tool_call_ms_by_tool": {k: _stats(v) for k, v in sorted(by_tool.items())},
    }


async def run(settings: Settings, since: datetime, until: datetime | None = None) -> dict[str, Any]:
    return measure(settings.database_owner_url.replace("postgresql+psycopg://", "postgresql://", 1), since, until)
