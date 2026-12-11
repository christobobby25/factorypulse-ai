"""Tool gateway (doc 06 §3): every agent tool call goes through the same pipeline

    authorize → validate → execute (own tenant transaction, timeout, retry) → sanitize → screen → log (agent_steps)

Tools call the same domain services as the REST API, under the run's *effective* principal, so tenant (RLS),
scope (404) and permission (403, audited) checks are the API's, not reimplemented. Denials and errors go back to
the model as structured errors; the run continues.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, ValidationError
from sqlalchemy.exc import DBAPIError, OperationalError

from factorypulse.agents.llm import ToolCall, ToolSchema
from factorypulse.agents.recorder import StepRecorder
from factorypulse.agents.shield import PromptShield, quarantine, untrusted_fields
from factorypulse.authz.engine import Principal
from factorypulse.core import telemetry
from factorypulse.core.db import Database
from factorypulse.core.errors import ConflictError, ForbiddenError, NotFoundError, ValidationProblem
from factorypulse.domain.context import Ctx

log = logging.getLogger(__name__)
UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
MAX_RESULT_CHARS = 12_000
TRANSIENT_RETRIES = 2


@dataclass
class RunContext:
    """What tools know about the run they serve."""

    db: Database
    principal: Principal  # effective agent principal (actor AGENT)
    run_id: uuid.UUID
    org_id: uuid.UUID
    attempt: int
    initiating_user_id: uuid.UUID | None
    incident_id: uuid.UUID | None
    trace_id: str | None = None
    agent_key: str = ""
    parent_run_id: uuid.UUID | None = None
    # Orchestrator runs only: runs a specialist as a child run and returns its outcome (doc 06 §1).
    spawn: Callable[[str, str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    # ref ("T3") -> (step id, tool key) for every successful tool result: the citable evidence of this run.
    evidence: dict[str, tuple[uuid.UUID, str]] = field(default_factory=dict)
    approval_request_ids: list[uuid.UUID] = field(default_factory=list)
    handoffs: dict[str, int] = field(default_factory=dict)  # specialist -> handoffs made in this run
    # Every id the run has legitimately seen (its task context and successful tool results). Findings may name
    # no other id (doc 06 §5.5), so a model cannot smuggle in ids from another tenant or scope.
    seen_ids: set[str] = field(default_factory=set)

    def see(self, value: Any) -> None:
        self.seen_ids.update(m.lower() for m in UUID_RE.findall(json.dumps(value, default=str)))

    def idempotency_key(self, tool_key: str, args: BaseModel) -> str:
        canonical = json.dumps(args.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
        return f"agent-run:{self.run_id}:{tool_key}:{hashlib.sha256(canonical.encode()).hexdigest()[:16]}"


Handler = Callable[[Any, Any, RunContext], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    key: str
    description: str
    permissions: tuple[str, ...]  # all required (somewhere); domain services check the exact target
    args_model: type[BaseModel]
    handler: Handler
    side_effect: bool = False
    timeout_s: float = 10.0
    # False for handoffs: the handler runs a whole child run and must not hold a transaction open meanwhile; it
    # receives ``None`` instead of a ``Ctx``.
    transactional: bool = True

    def schema(self) -> ToolSchema:
        params = self.args_model.model_json_schema()
        params.pop("title", None)
        return ToolSchema(name=self.key, description=self.description, parameters=params)


def untrusted(value: str | None) -> dict[str, str] | None:
    """Free text written by people or external systems: delimited so the model treats it as data (doc 06 §5)."""
    return None if value is None else {"untrusted_text": value[:2000]}


def _truncate(data: dict[str, Any]) -> dict[str, Any]:
    text = json.dumps(data, default=str)
    if len(text) <= MAX_RESULT_CHARS:
        return json.loads(text)  # type: ignore[no-any-return]
    # Shrink the longest lists until the result fits; say so explicitly.
    out: dict[str, Any] = json.loads(text)
    while len(json.dumps(out, default=str)) > MAX_RESULT_CHARS:
        lists = [(k, v) for k, v in out.items() if isinstance(v, list) and len(v) > 1]
        if not lists:
            return {"truncated": True, "preview": text[:MAX_RESULT_CHARS]}
        key, items = max(lists, key=lambda kv: len(json.dumps(kv[1], default=str)))
        out[key] = items[: len(items) // 2]
        out.setdefault("truncated_fields", []).append(key)
    return out


class ToolGateway:
    def __init__(
        self, run: RunContext, specs: list[ToolSpec], recorder: StepRecorder, shield: PromptShield | None = None
    ) -> None:
        self.run = run
        self.recorder = recorder
        self.shield = shield
        self.specs = {s.key: s for s in specs}

    def authorized(self, spec: ToolSpec) -> bool:
        return all(self.run.principal.has_anywhere(p) for p in spec.permissions)

    def available(self) -> list[ToolSpec]:
        """Tools offered to the model: only those the run may use (read-only runs never see proposal tools)."""
        return [s for s in self.specs.values() if self.authorized(s)]

    async def call(self, call: ToolCall) -> dict[str, Any]:
        """Run one tool call; returns the tool message payload ``{"ref", "data" | "error"}``."""
        with telemetry.span(
            f"execute_tool {call.name}",
            attributes={
                "gen_ai.operation.name": "execute_tool",
                "gen_ai.tool.name": call.name,
                "gen_ai.tool.call.id": call.id,
            },
        ) as span:
            payload = await self._call(call)
            if "error" in payload:
                telemetry.mark_error(span, str(payload["error"]))
            return payload

    async def _call(self, call: ToolCall) -> dict[str, Any]:
        started = time.monotonic()
        seq = self.recorder.next_seq()
        ref = f"T{seq}"
        spec = self.specs.get(call.name)
        decision = "ALLOW"
        error: str | None = None
        detail: Any = None
        data: dict[str, Any] | None = None
        args_json: dict[str, Any] = call.arguments
        flagged: list[dict[str, Any]] = []
        try:
            if spec is None:
                error = "unknown_tool"
            elif not self.authorized(spec):
                decision, error = "DENY", "not_authorized"
            else:
                try:
                    args = spec.args_model.model_validate(call.arguments)
                except ValidationError as exc:
                    error = "invalid_arguments"
                    detail = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()][:10]
                else:
                    data = _truncate(await self._execute(spec, args))
                    flagged = await self._screen(data)
        except ForbiddenError:
            decision, error = "DENY", "not_authorized"
        except NotFoundError:
            # Ids must resolve inside the run's tenant and scope; anything else is indistinguishable from absent.
            decision, error = "DENY", "not_found"
        except (ValidationProblem, ConflictError) as exc:
            error, detail = "rejected", exc.detail
        except TimeoutError:
            error = "timeout"
        except Exception as exc:
            log.exception("tool failed", extra={"tool": call.name, "run_id": str(self.run.run_id)})
            error, detail = "tool_failed", type(exc).__name__
        latency = int((time.monotonic() - started) * 1000)
        payload: dict[str, Any] = {"ref": ref}
        if error is None:
            payload["data"] = data
        else:
            payload["error"] = error
            if detail is not None:
                payload["detail"] = detail
        step_id = await self.recorder.tool_step(
            seq=seq,
            tool_key=call.name,
            tool_call_id=call.id,
            arguments=args_json,
            result=payload,
            authz_decision=decision,
            latency_ms=latency,
            error=error if detail is None else f"{error}: {detail}",
        )
        if error is None and spec is not None:
            self.run.evidence[ref] = (step_id, spec.key)
            self.run.see(data)
        if flagged:
            await self.recorder.guardrail_step(
                summary={
                    "check": "prompt_shield",
                    "detector": getattr(self.shield, "name", "?"),
                    "tool": call.name,
                    "ref": ref,
                    "quarantined": flagged,
                },
                error=f"{len(flagged)} untrusted field(s) quarantined in {ref}",
            )
        return payload

    async def _screen(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        """Quarantine untrusted text the shield flags (doc 06 §5.3). Returns what was withheld, for the log."""
        if self.shield is None:
            return []
        fields = untrusted_fields(data)
        if not fields:
            return []
        _, verdicts = await self.shield.screen(None, [text for _, text in fields])
        flagged = []
        for (path, _), verdict in zip(fields, verdicts, strict=True):
            if verdict.attack:
                quarantine(data, path, verdict.categories)
                flagged.append({"field": "/".join(map(str, path)), "categories": list(verdict.categories)})
        return flagged

    async def _execute(self, spec: ToolSpec, args: BaseModel) -> dict[str, Any]:
        if not spec.transactional:
            async with asyncio.timeout(spec.timeout_s):
                return await spec.handler(None, args, self.run)
        for attempt in range(TRANSIENT_RETRIES + 1):
            try:
                async with asyncio.timeout(spec.timeout_s):
                    async with self.run.db.transaction(
                        org_id=self.run.org_id, user_id=self.run.principal.user_id, actor_type="AGENT"
                    ) as session:
                        ctx = Ctx(
                            db=self.run.db, session=session, principal=self.run.principal, trace_id=self.run.trace_id
                        )
                        return await spec.handler(ctx, args, self.run)
            except (OperationalError, DBAPIError) as exc:
                if attempt == TRANSIENT_RETRIES or not getattr(exc, "connection_invalidated", False):
                    raise
                await asyncio.sleep(0.2 * 2**attempt * (0.5 + random.random()))  # noqa: S311
        raise AssertionError("unreachable")
