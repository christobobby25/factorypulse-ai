"""Persists the trace of an agent run (``agent_steps``) as it happens, so the UI can follow a live run.

Each step commits on its own. The same statement bumps the run's counters and renews its lease (a heartbeat),
and reports whether someone asked to cancel the run.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text

from factorypulse.core.db import Database
from factorypulse.core.ids import uuid7


class StepRecorder:
    def __init__(self, db: Database, *, org_id: uuid.UUID, run_id: uuid.UUID, attempt: int, lease_s: int) -> None:
        self.db = db
        self.org_id = org_id
        self.run_id = run_id
        self.attempt = attempt
        self.lease_s = lease_s
        self._seq = 0
        self.cancel_requested = False
        self.prompt_tokens = 0
        self.completion_tokens = 0
        self.cost_usd = 0.0
        self.steps = 0

    def next_seq(self) -> int:
        self._seq += 1
        return self._seq

    async def _insert(
        self,
        *,
        seq: int,
        kind: str,
        tool_key: str | None = None,
        tool_call_id: str | None = None,
        arguments: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        authz_decision: str | None = None,
        latency_ms: int | None = None,
        error: str | None = None,
        model: str | None = None,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        cost_usd: float = 0.0,
    ) -> uuid.UUID:
        step_id = uuid7()
        self.steps += 1
        self.prompt_tokens += prompt_tokens
        self.completion_tokens += completion_tokens
        self.cost_usd += cost_usd
        async with self.db.transaction(org_id=self.org_id, actor_type="AGENT") as session:
            await session.execute(
                text("""
                    INSERT INTO agent_steps (id, organization_id, agent_run_id, attempt, seq, kind, tool_key,
                        tool_call_id, arguments, result_summary, authz_decision, latency_ms, error, model,
                        prompt_tokens, completion_tokens)
                    VALUES (:id, :org, :run, :attempt, :seq, :kind, :tool, :call, CAST(:args AS jsonb),
                        CAST(:result AS jsonb), :authz, :latency, :error, :model, :pt, :ct)
                """),
                {
                    "id": step_id,
                    "org": self.org_id,
                    "run": self.run_id,
                    "attempt": self.attempt,
                    "seq": seq,
                    "kind": kind,
                    "tool": tool_key,
                    "call": tool_call_id,
                    "args": json.dumps(arguments, default=str) if arguments is not None else None,
                    "result": json.dumps(result, default=str) if result is not None else None,
                    "authz": authz_decision,
                    "latency": latency_ms,
                    "error": error[:2000] if error else None,
                    "model": model,
                    "pt": prompt_tokens,
                    "ct": completion_tokens,
                },
            )
            cancel = (
                await session.execute(
                    text("""
                        UPDATE agent_runs r SET step_count = step_count + 1,
                            prompt_tokens = prompt_tokens + :pt, completion_tokens = completion_tokens + :ct,
                            cost_usd = cost_usd + :cost,
                            lease_expires_at = now() + make_interval(secs => :lease), updated_at = now()
                        WHERE r.id = :run
                        -- a child run stops when its parent is cancelled
                        RETURNING r.cancel_requested OR coalesce(
                            (SELECT p.cancel_requested FROM agent_runs p WHERE p.id = r.parent_run_id), false)
                    """),
                    {
                        "pt": prompt_tokens,
                        "ct": completion_tokens,
                        "cost": cost_usd,
                        "lease": self.lease_s,
                        "run": self.run_id,
                    },
                )
            ).scalar()
        self.cancel_requested = bool(cancel)
        return step_id

    async def model_step(
        self,
        *,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        cost_usd: float,
        latency_ms: int,
        summary: dict[str, Any],
        error: str | None = None,
    ) -> uuid.UUID:
        """Model calls store metadata only (what was requested, not the prompt text)."""
        return await self._insert(
            seq=self.next_seq(),
            kind="MODEL_CALL",
            model=model,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost_usd,
            latency_ms=latency_ms,
            result=summary,
            error=error,
        )

    async def tool_step(
        self,
        *,
        seq: int,
        tool_key: str,
        tool_call_id: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        authz_decision: str,
        latency_ms: int,
        error: str | None,
    ) -> uuid.UUID:
        return await self._insert(
            seq=seq,
            kind="TOOL_CALL",
            tool_key=tool_key,
            tool_call_id=tool_call_id,
            arguments=arguments,
            result=result,
            authz_decision=authz_decision,
            latency_ms=latency_ms,
            error=error,
        )

    async def guardrail_step(self, *, summary: dict[str, Any], error: str | None = None) -> uuid.UUID:
        return await self._insert(seq=self.next_seq(), kind="GUARDRAIL", result=summary, error=error)
