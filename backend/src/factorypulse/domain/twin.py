"""Digital twin (ADR-0003): the asset hierarchy, equipment relationships and live machine state as one graph, and a
DTDL v3 export.

The twin is not a second store: it is read from the hierarchy tables, ``equipment_relationships`` and
``machine_state``. Visibility follows the hierarchy read rule (doc 03): a principal sees every node inside its
``asset:read`` scopes plus the *names* of their ancestors, so a line-scoped user's graph shows their factory and
department as context but no sibling lines. Live state is attached only where the principal holds
``telemetry:read``.
"""

from __future__ import annotations

import uuid
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import text

from factorypulse.authz.engine import org_path as authz_org_path
from factorypulse.core.errors import NotFoundError, ValidationProblem
from factorypulse.domain.context import Ctx

NodeKind = Literal["organization", "factory", "department", "line", "machine", "sensor"]
LEVELS: tuple[NodeKind, ...] = ("organization", "factory", "department", "line", "machine", "sensor")
MAX_NODES = 5000

# kind -> (table, parent column, label expression, code expression)
_TABLES: dict[str, tuple[str, str, str, str]] = {
    "factory": ("factories", "organization_id", "t.name", "t.code"),
    "department": ("departments", "factory_id", "t.name", "t.code"),
    "line": ("production_lines", "department_id", "t.name", "t.code"),
    "machine": ("machines", "line_id", "t.name", "t.asset_tag"),
    "sensor": ("sensors", "machine_id", "t.sensor_type || ' #' || t.ordinal", "t.sensor_type"),
}


class TwinState(BaseModel):
    state: str
    health_score: float
    active_anomalies: int
    observed_at: str


class TwinNode(BaseModel):
    id: uuid.UUID
    kind: NodeKind
    name: str
    code: str | None
    parent_id: uuid.UUID | None
    context_only: bool = Field(
        default=False, description="An ancestor shown for orientation; the caller has no scope inside it"
    )
    properties: dict[str, Any] = Field(default_factory=dict)
    state: TwinState | None = None


class TwinEdge(BaseModel):
    source: uuid.UUID
    target: uuid.UUID
    relation: Literal["CONTAINS", "INSTRUMENTS", "FEEDS", "DEPENDS_ON", "SHARES_UTILITY"]


class TwinGraph(BaseModel):
    root_id: uuid.UUID
    root_kind: NodeKind
    nodes: list[TwinNode]
    edges: list[TwinEdge]
    truncated: bool = False


async def _resolve_root(ctx: Ctx, root: uuid.UUID | None) -> tuple[uuid.UUID, NodeKind, str]:
    if root is None or root == ctx.org_id:
        return ctx.org_id, "organization", authz_org_path(ctx.org_id)
    union = " UNION ALL ".join(
        f"SELECT '{kind}' AS kind, scope_path::text AS path FROM {table} t "  # noqa: S608 - fixed names
        f"WHERE id = :id AND archived_at IS NULL"
        for kind, (table, *_rest) in _TABLES.items()
        if kind in ("factory", "department", "line")
    )
    row = (await ctx.session.execute(text(union), {"id": root})).first()
    if row is None or not ctx.principal.can_see("asset:read", row.path):
        raise NotFoundError("Twin root not found")
    return root, row.kind, row.path


def _visible(ctx: Ctx, path: str) -> tuple[bool, bool]:
    """(visible, context_only) under the hierarchy read rule."""
    paths = ctx.principal.allowed_paths("asset:read")
    if paths is None:
        return True, False
    inside = any(path == p or path.startswith(p + ".") for p in paths)
    if inside:
        return True, False
    ancestor = any(p.startswith(path + ".") for p in paths)
    return ancestor, ancestor


async def graph(ctx: Ctx, *, root: uuid.UUID | None, depth: int | None, include_sensors: bool = False) -> TwinGraph:
    root_id, root_kind, root_path = await _resolve_root(ctx, root)
    if ctx.principal.allowed_paths("asset:read") == []:
        raise NotFoundError("Twin root not found")
    start = LEVELS.index(root_kind)
    last = len(LEVELS) - (1 if include_sensors else 2)
    if depth is not None:
        if depth < 1:
            raise ValidationProblem("depth must be at least 1")
        last = min(last, start + depth)
    nodes: list[TwinNode] = []
    if root_kind == "organization":
        name = await ctx.session.execute(text("SELECT name FROM organizations WHERE id = :id"), {"id": ctx.org_id})
        _, org_context = _visible(ctx, root_path)
        nodes.append(
            TwinNode(
                id=ctx.org_id,
                kind="organization",
                name=name.scalar_one(),
                code=None,
                parent_id=None,
                context_only=org_context,
            )
        )
    truncated = False
    for level in range(max(start, 1), last + 1):
        kind = LEVELS[level]
        table, parent_col, label, code = _TABLES[kind]
        extra = {
            "machine": ", t.criticality, t.line_position, mm.machine_type, mm.manufacturer, mm.model",
            "line": ", t.product_family, t.target_units_per_hour",
            "factory": ", t.country, t.timezone",
            "sensor": ", t.unit, t.sample_hz",
        }.get(kind, "")
        join = " JOIN machine_models mm ON mm.id = t.machine_model_id" if kind == "machine" else ""
        rows = (
            await ctx.session.execute(
                text(
                    f"SELECT t.id, {label} AS name, {code} AS code, t.{parent_col} AS parent_id, "  # noqa: S608
                    f"t.scope_path::text AS path{extra} FROM {table} t{join} "
                    f"WHERE t.archived_at IS NULL AND t.scope_path <@ CAST(:root AS ltree) ORDER BY 3, 1 LIMIT :cap"
                ),
                {"root": root_path, "cap": MAX_NODES + 1},
            )
        ).mappings()
        for r in rows:
            if level == start and r["id"] != root_id:
                continue
            visible, context_only = _visible(ctx, r["path"])
            if not visible or (context_only and kind in ("machine", "sensor")):
                continue
            props = {
                k: v for k, v in r.items() if k not in ("id", "name", "code", "parent_id", "path") and v is not None
            }
            nodes.append(
                TwinNode(
                    id=r["id"],
                    kind=kind,
                    name=r["name"],
                    code=r["code"],
                    parent_id=None if level == start else r["parent_id"],
                    context_only=context_only,
                    properties={k: (float(v) if hasattr(v, "is_finite") else v) for k, v in props.items()},
                )
            )
            if len(nodes) > MAX_NODES:
                truncated = True
                break
        if truncated:
            break
    ids = {n.id for n in nodes}
    # A context-only ancestor of the root is dropped from the edges below: the root is the top of this graph.
    nodes = [n for n in nodes if n.parent_id is None or n.parent_id in ids or n.id == root_id]
    ids = {n.id for n in nodes}
    edges = [
        TwinEdge(source=n.parent_id, target=n.id, relation="CONTAINS")
        for n in nodes
        if n.parent_id is not None and n.kind != "sensor"
    ] + [
        TwinEdge(source=n.id, target=n.parent_id, relation="INSTRUMENTS")
        for n in nodes
        if n.kind == "sensor" and n.parent_id
    ]
    machines = [n for n in nodes if n.kind == "machine"]
    if machines:
        rel = await ctx.session.execute(
            text("""SELECT source_machine_id, target_machine_id, relation FROM equipment_relationships
                    WHERE source_machine_id = ANY(:ids) AND target_machine_id = ANY(:ids)
                    ORDER BY relation, source_machine_id"""),
            {"ids": [m.id for m in machines]},
        )
        edges += [TwinEdge(source=r[0], target=r[1], relation=r[2]) for r in rel if r[0] in ids and r[1] in ids]
        await _attach_state(ctx, machines)
    return TwinGraph(root_id=root_id, root_kind=root_kind, nodes=nodes, edges=edges, truncated=truncated)


async def _attach_state(ctx: Ctx, machines: list[TwinNode]) -> None:
    if ctx.principal.allowed_paths("telemetry:read") == []:
        return
    rows = await ctx.session.execute(
        text("""SELECT s.machine_id, s.state, s.health_score, s.active_anomalies, s.observed_at, m.scope_path::text
                FROM machine_state s JOIN machines m ON m.id = s.machine_id WHERE s.machine_id = ANY(:ids)"""),
        {"ids": [m.id for m in machines]},
    )
    by_id = {m.id: m for m in machines}
    for r in rows:
        if not ctx.principal.can_see("telemetry:read", r[5]):
            continue
        by_id[r[0]].state = TwinState(
            state=r[1], health_score=float(r[2]), active_anomalies=int(r[3]), observed_at=r[4].isoformat()
        )


# ------------------------------------------------------------------ DTDL v3 export

DTMI = "dtmi:factorypulse:{name};1"
_MODEL_NAMES = {
    "organization": "Organization",
    "factory": "Factory",
    "department": "Department",
    "line": "ProductionLine",
    "machine": "Machine",
    "sensor": "Sensor",
}
_PROPERTIES: dict[str, list[tuple[str, str]]] = {
    "organization": [("name", "string")],
    "factory": [("name", "string"), ("code", "string"), ("country", "string"), ("timezone", "string")],
    "department": [("name", "string"), ("code", "string")],
    "line": [
        ("name", "string"),
        ("code", "string"),
        ("product_family", "string"),
        ("target_units_per_hour", "integer"),
    ],
    "machine": [
        ("name", "string"),
        ("code", "string"),
        ("machine_type", "string"),
        ("manufacturer", "string"),
        ("model", "string"),
        ("criticality", "string"),
        ("line_position", "integer"),
    ],
    "sensor": [("name", "string"), ("code", "string"), ("unit", "string"), ("sample_hz", "double")],
}
_CHILD = {"organization": "factory", "factory": "department", "department": "line", "line": "machine"}


def dtdl_models() -> list[dict[str, Any]]:
    """DTDL v3 interfaces for the hierarchy, with the live state as properties of Machine."""
    models = []
    for kind, name in _MODEL_NAMES.items():
        contents: list[dict[str, Any]] = [
            {"@type": "Property", "name": prop, "schema": schema} for prop, schema in _PROPERTIES[kind]
        ]
        if kind in _CHILD:
            contents.append(
                {"@type": "Relationship", "name": "contains", "target": DTMI.format(name=_MODEL_NAMES[_CHILD[kind]])}
            )
        if kind == "machine":
            contents += [
                {"@type": "Property", "name": "state", "schema": "string"},
                {"@type": "Property", "name": "health_score", "schema": "double"},
                {"@type": "Property", "name": "active_anomalies", "schema": "integer"},
            ]
            contents += [
                {"@type": "Relationship", "name": rel, "target": DTMI.format(name="Machine")}
                for rel in ("feeds", "dependsOn", "sharesUtility")
            ]
        if kind == "sensor":
            contents.append({"@type": "Relationship", "name": "instruments", "target": DTMI.format(name="Machine")})
        models.append(
            {
                "@context": "dtmi:dtdl:context;3",
                "@id": DTMI.format(name=name),
                "@type": "Interface",
                "displayName": name,
                "contents": contents,
            }
        )
    return models


_REL_NAMES = {
    "CONTAINS": "contains",
    "INSTRUMENTS": "instruments",
    "FEEDS": "feeds",
    "DEPENDS_ON": "dependsOn",
    "SHARES_UTILITY": "sharesUtility",
}


async def export_dtdl(ctx: Ctx, *, root: uuid.UUID | None) -> dict[str, Any]:
    """Models, twins and relationships in the shape of an Azure Digital Twins import job, so the twin can move to
    ADT later (ADR-0003) without a translation step."""
    g = await graph(ctx, root=root, depth=None, include_sensors=True)
    twins = []
    for n in g.nodes:
        if n.context_only:
            continue
        props: dict[str, Any] = {"name": n.name}
        if n.code is not None:
            props["code"] = n.code
        allowed = {p for p, _ in _PROPERTIES[n.kind]}
        props.update({k: v for k, v in n.properties.items() if k in allowed})
        if n.state is not None:
            props.update(
                state=n.state.state, health_score=n.state.health_score, active_anomalies=n.state.active_anomalies
            )
        twins.append({"$dtId": str(n.id), "$metadata": {"$model": DTMI.format(name=_MODEL_NAMES[n.kind])}, **props})
    exported = {t["$dtId"] for t in twins}
    relationships = [
        {
            "$relationshipId": f"{e.relation.lower()}-{e.source}-{e.target}",
            "$sourceId": str(e.source),
            "$relationshipName": _REL_NAMES[e.relation],
            "$targetId": str(e.target),
        }
        for e in g.edges
        if str(e.source) in exported and str(e.target) in exported
    ]
    return {
        "header": {"fileVersion": "1.0.0", "author": "factorypulse", "organization": str(ctx.org_id)},
        "models": dtdl_models(),
        "twins": twins,
        "relationships": relationships,
    }
