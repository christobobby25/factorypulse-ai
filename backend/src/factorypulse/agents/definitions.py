"""Agent definitions (doc 06 §4 "Versioning"): code declares each version; ``sync_definitions`` registers it.

A definition is immutable once registered: changing a prompt without bumping the version is refused, so every
run stays reproducible from ``agent_runs.agent_definition_id``.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass, field
from functools import cached_property
from importlib import resources
from typing import Any

from pydantic import BaseModel
from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncSession

from factorypulse.agents.findings import MaintenanceFindings


@dataclass(frozen=True)
class AgentSpec:
    agent_key: str
    version: str
    display_name: str
    model_deployment: str  # deployment *class*; resolved to a provider model by configuration
    tool_keys: tuple[str, ...]
    allowed_permissions: tuple[str, ...]  # the agent principal's ceiling (doc 03 §4)
    output_model: type[BaseModel]
    limits: dict[str, Any] = field(default_factory=dict)
    active: bool = True

    @cached_property
    def prompt(self) -> str:
        return (
            resources.files("factorypulse.agents")
            .joinpath(f"prompts/{self.agent_key}/{self.version}.md")
            .read_text(encoding="utf-8")
        )

    @property
    def prompt_sha256(self) -> str:
        return hashlib.sha256(self.prompt.encode()).hexdigest()

    @property
    def definition_id(self) -> uuid.UUID:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"factorypulse:agent:{self.agent_key}:{self.version}")


MAINTENANCE = AgentSpec(
    agent_key="maintenance",
    version="1.0.0",
    display_name="Predictive Maintenance agent",
    model_deployment="specialist-mini",
    tool_keys=(
        "get_incident",
        "get_machine_status",
        "get_machine_anomalies",
        "get_machine_history",
        "get_maintenance_history",
        "create_maintenance_request",
        "propose_machine_shutdown",
    ),
    allowed_permissions=(
        "asset:read",
        "telemetry:read",
        "anomaly:read",
        "incident:read",
        "maintenance_work_order:read",
        "machine_shutdown:read",
        "technician:read",
        "approval_request:create",
    ),
    output_model=MaintenanceFindings,
    limits={"max_steps": 10, "timeout_s": 90, "max_output_tokens": 2000},
)

AGENTS: dict[str, AgentSpec] = {MAINTENANCE.agent_key: MAINTENANCE}

# Until the orchestrator ships (M5), incident investigations go straight to the maintenance specialist.
ROUTES: dict[str, str] = {"orchestrator": "maintenance"}


def resolve(agent_key: str) -> AgentSpec:
    spec = AGENTS.get(ROUTES.get(agent_key, agent_key))
    if spec is None:
        raise KeyError(agent_key)
    return spec


class DefinitionDriftError(RuntimeError):
    pass


_SELECT = text("SELECT prompt_sha256, tool_keys FROM agent_definitions WHERE agent_key = :k AND version = :v")
_DEACTIVATE = text("UPDATE agent_definitions SET active = false WHERE agent_key = :k AND active")
_INSERT = text("""
    INSERT INTO agent_definitions (id, agent_key, version, model_deployment, prompt_sha256, tool_keys, limits, active)
    VALUES (:id, :k, :v, :m, :sha, :tools, CAST(:limits AS jsonb), :active)
""")


def _plan(existing: Any, spec: AgentSpec) -> bool:
    """True when ``spec`` must be inserted; raises when a registered version changed."""
    if existing is None:
        return True
    if existing.prompt_sha256 != spec.prompt_sha256 or list(existing.tool_keys) != list(spec.tool_keys):
        raise DefinitionDriftError(f"{spec.agent_key} {spec.version} changed since it was registered: bump the version")
    return False


def _params(spec: AgentSpec) -> dict[str, Any]:
    return {
        "id": spec.definition_id,
        "k": spec.agent_key,
        "v": spec.version,
        "m": spec.model_deployment,
        "sha": spec.prompt_sha256,
        "tools": list(spec.tool_keys),
        "limits": json.dumps(spec.limits),
        "active": spec.active,
    }


async def sync_definitions(session: AsyncSession) -> None:
    """Register every declared version (idempotent). Refuses a changed prompt or toolset under an existing
    version."""
    for spec in AGENTS.values():
        existing = (await session.execute(_SELECT, {"k": spec.agent_key, "v": spec.version})).first()
        if _plan(existing, spec):
            if spec.active:
                await session.execute(_DEACTIVATE, {"k": spec.agent_key})
            await session.execute(_INSERT, _params(spec))


def sync_definitions_sync(conn: Connection) -> None:
    """The same, on a synchronous connection (migrations, seed tool, tests)."""
    for spec in AGENTS.values():
        existing = conn.execute(_SELECT, {"k": spec.agent_key, "v": spec.version}).first()
        if _plan(existing, spec):
            if spec.active:
                conn.execute(_DEACTIVATE, {"k": spec.agent_key})
            conn.execute(_INSERT, _params(spec))
