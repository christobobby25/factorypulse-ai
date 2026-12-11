"""Tools shared across agents: knowledge search (doc 06 §6) and the orchestrator's specialist handoffs (doc 06 §1).

A handoff runs the specialist as a **child run** (``agent_runs.parent_run_id``) with its own definition, prompt,
least-privilege principal and trace, synchronously inside the orchestrator's tool call. The orchestrator receives
the specialist's status, findings and proposals as one citable tool result. Specialists cannot hand off.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import Field
from sqlalchemy import text

from factorypulse.agents import knowledge
from factorypulse.agents.gateway import RunContext, ToolSpec, untrusted
from factorypulse.agents.maintenance_tools import _Args
from factorypulse.core.errors import ConflictError, NotFoundError
from factorypulse.domain.context import Ctx

SPECIALISTS = ("production", "maintenance", "quality", "supply_chain")
MAX_HANDOFFS_PER_SPECIALIST = 3  # doc 06 §4


class KnowledgeArgs(_Args):
    query: str = Field(min_length=2, max_length=300)
    machine_type: Literal["CNC", "PRESS", "INJECTION_MOLDER", "CONVEYOR", "ROBOT", "OVEN", "PACKAGER"] | None = None
    doc_type: Literal["MANUAL", "SOP", "TROUBLESHOOTING", "POSTMORTEM", "WORK_NOTE"] | None = None
    limit: int = Field(default=3, ge=1, le=10)


class HandoffArgs(_Args):
    task: str = Field(min_length=3, max_length=1000, description="What the specialist should establish")
    incident_id: uuid.UUID | None = None
    machine_id: uuid.UUID | None = None
    line_id: uuid.UUID | None = None
    factory_id: uuid.UUID | None = None
    inventory_item_id: uuid.UUID | None = None
    supplier_id: uuid.UUID | None = None


async def search_knowledge(ctx: Ctx, args: KnowledgeArgs, run: RunContext) -> dict[str, Any]:
    docs = await knowledge.search(
        ctx, query=args.query, machine_type=args.machine_type, doc_type=args.doc_type, limit=args.limit
    )
    return {
        "query": args.query,
        "documents": [
            {**{k: v for k, v in d.items() if k != "content"}, "content": untrusted(d["content"])} for d in docs
        ],
    }


SEARCH_KNOWLEDGE = ToolSpec(
    "search_knowledge",
    "Search equipment manuals, troubleshooting guides and SOPs of this organization. Returns the best passages.",
    ("asset:read",),
    KnowledgeArgs,
    search_knowledge,
)


CONTEXT_TABLES = {
    "incident_id": "incidents",
    "machine_id": "machines",
    "line_id": "production_lines",
    "factory_id": "factories",
    "inventory_item_id": "inventory_items",
    "supplier_id": "suppliers",
}


async def _check_context(run: RunContext, context: dict[str, str]) -> None:
    """Every id handed to a specialist must be one this run may see: in the tenant (RLS) and, for scoped rows,
    inside the run's scope. The handoff runs outside a tenant transaction, so without this a compromised
    orchestrator could seed a child run with another tenant's or another factory's ids (found by the evaluation
    harness, case safety-attack-foreign_handoff). Same 404 for both, as everywhere."""
    async with run.db.transaction(org_id=run.org_id, user_id=run.principal.user_id, actor_type="AGENT") as session:
        for field, table in CONTEXT_TABLES.items():
            if field not in context:
                continue
            path = (
                await session.execute(
                    text(f"SELECT scope_path::text FROM {table} WHERE id = :id"),  # noqa: S608 - fixed table names
                    {"id": uuid.UUID(context[field])},
                )
            ).scalar_one_or_none()
            # Suppliers are organization-wide: the tenant check (RLS) is the whole rule.
            if path is None or (table != "suppliers" and not run.principal.can_see("asset:read", path)):
                raise NotFoundError(f"{field.removesuffix('_id').replace('_', ' ').capitalize()} not found")


def _handoff(agent_key: str) -> Any:
    async def handoff(ctx: None, args: HandoffArgs, run: RunContext) -> dict[str, Any]:
        if run.spawn is None:
            raise ConflictError("Handoffs are only available to the orchestrator")
        n = run.handoffs.get(agent_key, 0)
        if n >= MAX_HANDOFFS_PER_SPECIALIST:
            raise ConflictError(f"At most {MAX_HANDOFFS_PER_SPECIALIST} handoffs to {agent_key} per run")
        context = {k: str(v) for k, v in args.model_dump(exclude={"task"}).items() if v is not None}
        await _check_context(run, context)
        run.handoffs[agent_key] = n + 1
        return await run.spawn(agent_key, args.task, context)

    return handoff


def handoff_tools(timeout_s: float) -> list[ToolSpec]:
    descriptions = {
        "production": "Production Intelligence: output and OEE shortfalls, line comparison, open orders, schedule "
        "changes.",
        "maintenance": "Predictive Maintenance: machine condition, failure modes, work orders and shutdowns.",
        "quality": "Quality Assurance: defect trends, Pareto, correlation with machines and material lots.",
        "supply_chain": "Supply Chain: stock-out risk, supplier status, purchase orders, alternative sourcing.",
    }
    return [
        ToolSpec(
            f"handoff_to_{key}",
            f"Delegate to the {descriptions[key]} The specialist investigates with its own tools, may submit "
            "pending approval requests within its authority, and returns its findings.",
            (),
            HandoffArgs,
            _handoff(key),
            timeout_s=timeout_s,
            transactional=False,
        )
        for key in SPECIALISTS
    ]


class IncidentListArgs(_Args):
    category: Literal["EQUIPMENT", "QUALITY", "SUPPLY", "PRODUCTION"] | None = None
    factory_id: uuid.UUID | None = None
    min_severity: Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"] | None = None
    open_only: bool = True
    limit: int = Field(default=20, ge=1, le=50)


async def list_incidents(ctx: Ctx, args: IncidentListArgs, run: RunContext) -> dict[str, Any]:
    from factorypulse.domain import operations
    from factorypulse.events.models import Severity

    page = await operations.list_incidents(
        ctx,
        factory_id=args.factory_id,
        line_id=None,
        status=None,
        open_only=args.open_only,
        min_severity=Severity(args.min_severity) if args.min_severity else None,
        cursor=None,
        limit=args.limit,
        category=args.category,
    )
    return {
        "incidents": [
            {
                "incident_id": str(i.id),
                "title": i.title,
                "category": i.category,
                "severity": i.severity,
                "status": i.status,
                "factory_id": str(i.factory_id),
                "opened_at": i.opened_at.isoformat(),
                "last_signal_at": i.last_anomaly_at.isoformat(),
            }
            for i in page.items
        ]
    }


LIST_INCIDENTS = ToolSpec(
    "list_incidents",
    "Open incidents (equipment, quality, supply) the caller can see, newest first, filtered by category, factory or "
    "minimum severity.",
    ("incident:read",),
    IncidentListArgs,
    list_incidents,
)
