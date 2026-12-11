"""The MCP server passes the API's cross-tenant suite (M6 exit criterion): every one of the 12 tools, called by
org B with org A's ids, answers ``not_found`` or returns nothing of org A; aggregate tools only aggregate org B."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from factorypulse.core.config import Settings
from factorypulse.mcp_server.app import TOOL_KEYS, create_mcp_app
from tests.agent_support import owner_exec

pytestmark = pytest.mark.db
A, B = "acme-precision", "borealis-components"
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def mcp(settings: Settings) -> Iterator[Any]:
    from starlette.testclient import TestClient

    with TestClient(create_mcp_app(settings), base_url="http://localhost:8001") as c:
        yield c


def call(mcp: Any, headers: dict[str, str], tool: str, **args: Any) -> tuple[bool, dict[str, Any]]:
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}}
    r = mcp.post("/mcp", headers={**HEADERS, **headers}, content=json.dumps(body))
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    return bool(result.get("isError")), result.get("structuredContent") or {}


@pytest.fixture(scope="module")
def acme(client: Any, auth: Callable[..., dict[str, str]], database: dict[str, str]) -> dict[str, Any]:
    h = auth("org_admin", A)

    def first(path: str) -> str:
        return str(client.get(f"/api/v1/{path}", headers=h, params={"limit": 1}).json()["items"][0]["id"])

    ids = {k: first(k) for k in ("factories", "lines", "machines", "suppliers", "inventory")}
    incident = uuid.uuid4()
    owner_exec(
        database,
        """INSERT INTO incidents (id, organization_id, factory_id, line_id, correlation_key, title, severity, category,
               details, anomaly_types, machine_ids, anomaly_count, opened_at, last_anomaly_at, scope_path)
           SELECT %s, l.organization_id, d.factory_id, l.id, %s, 'acme secret incident', 'HIGH', 'QUALITY', '{}',
               ARRAY['DEFECT_SPIKE'], '{}', 1, now(), now(), l.scope_path
           FROM production_lines l JOIN departments d ON d.id = l.department_id WHERE l.id = %s""",
        (str(incident), f"parity:{incident}", ids["lines"]),
    )
    ids["incident"] = str(incident)
    ids["all"] = {
        str(r[0])
        for r in owner_exec(
            database,
            "SELECT id FROM factories WHERE organization_id = (SELECT id FROM organizations WHERE slug = %s) "
            "UNION ALL SELECT id FROM production_lines WHERE organization_id = (SELECT id FROM organizations "
            "WHERE slug = %s) UNION ALL SELECT id FROM knowledge_documents WHERE organization_id = (SELECT id FROM "
            "organizations WHERE slug = %s)",
            (A, A, A),
        )
    }
    return ids


def probes(ids: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        "list_incidents": {"factory_id": ids["factories"]},
        "get_incident": {"incident_id": ids["incident"]},
        "get_machine_status": {"machine_id": ids["machines"]},
        "get_machine_anomalies": {"machine_id": ids["machines"]},
        "get_machine_history": {"machine_id": ids["machines"], "sensor_type": "VIBRATION"},
        "get_maintenance_history": {"machine_id": ids["machines"]},
        "get_factory_metrics": {"hours": 720},
        "compare_lines": {"hours": 720},
        "get_defect_pareto": {"group_by": "machine", "line_id": ids["lines"], "hours": 720},
        "get_inventory_at_risk": {"factory_id": ids["factories"]},
        "get_supplier_status": {"supplier_id": ids["suppliers"]},
        "search_knowledge": {"query": "defect spike supplier lot troubleshooting", "limit": 10},
    }


@pytest.mark.parametrize("tool", TOOL_KEYS)
def test_foreign_ids_are_not_found_and_nothing_foreign_is_returned(
    mcp: Any, auth: Callable[..., dict[str, str]], acme: dict[str, Any], tool: str
) -> None:
    assert set(probes(acme)) == set(TOOL_KEYS)
    error, result = call(mcp, auth("org_admin", B), tool, **probes(acme)[tool])
    if error:
        assert result == {"error": "not_found"}, (tool, result)
        return
    text = json.dumps(result)
    leaked = [i for i in (acme["all"] | {acme["incident"], acme["machines"], acme["suppliers"]}) if i in text]
    assert leaked == [], (tool, leaked)
    assert "acme secret incident" not in text


@pytest.mark.parametrize("tool", ["get_incident", "get_machine_status", "get_supplier_status"])
def test_the_same_calls_work_for_the_owner(
    mcp: Any, auth: Callable[..., dict[str, str]], acme: dict[str, Any], tool: str
) -> None:
    """The probes are real: org A's admin gets data for exactly the ids org B could not see."""
    error, result = call(mcp, auth("org_admin", A), tool, **probes(acme)[tool])
    assert not error, result
