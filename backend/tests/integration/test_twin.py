"""Digital twin (ADR-0003, M7): graph shape, hierarchy visibility, live state and the DTDL export."""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

import pytest

from tests.agent_support import owner_exec

pytestmark = pytest.mark.db
API = "/api/v1"
Auth = Callable[..., dict[str, str]]


def _graph(client: Any, h: dict[str, str], **params: Any) -> dict[str, Any]:
    r = client.get(f"{API}/twin/graph", headers=h, params=params)
    assert r.status_code == 200, r.text
    return r.json()  # type: ignore[no-any-return]


def test_org_graph_is_the_hierarchy_with_process_flow(client: Any, auth: Auth) -> None:
    g = _graph(client, auth("org_admin"))
    kinds = Counter(n["kind"] for n in g["nodes"])
    assert g["root_kind"] == "organization" and kinds["organization"] == 1
    assert kinds["factory"] >= 2 and kinds["line"] >= 4 and kinds["machine"] >= 20 and "sensor" not in kinds
    assert not any(n["context_only"] for n in g["nodes"])
    rels = Counter(e["relation"] for e in g["edges"])
    assert rels["CONTAINS"] == len(g["nodes"]) - 1  # a tree: every node but the root has one parent
    assert rels["FEEDS"] > 0
    ids = {n["id"] for n in g["nodes"]}
    assert all(e["source"] in ids and e["target"] in ids for e in g["edges"])
    machine = next(n for n in g["nodes"] if n["kind"] == "machine")
    assert {"machine_type", "criticality"} <= machine["properties"].keys()


def test_depth_root_and_sensors(client: Any, auth: Auth) -> None:
    h = auth("org_admin")
    factory = next(n for n in _graph(client, h)["nodes"] if n["kind"] == "factory")
    g = _graph(client, h, root=factory["id"], depth=1)
    assert g["root_kind"] == "factory" and {n["kind"] for n in g["nodes"]} == {"factory", "department"}
    line = next(n for n in _graph(client, h, root=factory["id"])["nodes"] if n["kind"] == "line")
    g = _graph(client, h, root=line["id"], include_sensors=True)
    assert {n["kind"] for n in g["nodes"]} == {"line", "machine", "sensor"}
    assert any(e["relation"] == "INSTRUMENTS" for e in g["edges"])


def test_line_scoped_user_sees_their_line_with_ancestors_as_context(client: Any, auth: Auth) -> None:
    h = auth("maintenance_technician")
    line_id = next(r["scope_id"] for r in client.get(f"{API}/me", headers=h).json()["roles"])
    g = _graph(client, h)
    lines = [n for n in g["nodes"] if n["kind"] == "line"]
    assert [n["id"] for n in lines] == [line_id]
    context = {n["kind"] for n in g["nodes"] if n["context_only"]}
    assert context == {"organization", "factory", "department"}
    machines = [n for n in g["nodes"] if n["kind"] == "machine"]
    assert machines and all(n["parent_id"] == line_id for n in machines)
    # Another line of the same tenant, and another tenant's factory, are not roots they may use.
    other_line = next(
        n for n in _graph(client, auth("org_admin"))["nodes"] if n["kind"] == "line" and n["id"] != line_id
    )
    assert client.get(f"{API}/twin/graph", headers=h, params={"root": other_line["id"]}).status_code == 404
    foreign = next(
        n for n in _graph(client, auth("org_admin", org="borealis-components"))["nodes"] if n["kind"] == "factory"
    )
    assert client.get(f"{API}/twin/graph", headers=auth("org_admin"), params={"root": foreign["id"]}).status_code == 404


def test_live_state_needs_telemetry_permission(client: Any, auth: Auth, database: dict[str, str]) -> None:
    g = _graph(client, auth("org_admin"))
    machine = next(n for n in g["nodes"] if n["kind"] == "machine")
    owner_exec(
        database,
        """INSERT INTO machine_state (machine_id, organization_id, state, last_readings, health_score,
               active_anomalies, last_seq, observed_at, updated_at)
           SELECT id, organization_id, 'FAULT', '{}', 41.5, 2, 1, now(), now() FROM machines WHERE id = %s
           ON CONFLICT (machine_id) DO UPDATE SET state = 'FAULT', health_score = 41.5, active_anomalies = 2""",
        (machine["id"],),
    )
    try:
        seen = next(n for n in _graph(client, auth("org_admin"))["nodes"] if n["id"] == machine["id"])
        assert seen["state"]["state"] == "FAULT" and seen["state"]["health_score"] == 41.5
        # The supply chain manager reads assets but not telemetry: the same node without state.
        audited = next(n for n in _graph(client, auth("supply_chain_manager"))["nodes"] if n["id"] == machine["id"])
        assert audited["state"] is None
    finally:
        owner_exec(database, "DELETE FROM machine_state WHERE machine_id = %s", (machine["id"],))


def test_dtdl_export(client: Any, auth: Auth) -> None:
    r = client.get(f"{API}/twin/export", headers=auth("org_admin"), params={"format": "dtdl"})
    assert r.status_code == 200
    doc = r.json()
    models = {m["@id"]: m for m in doc["models"]}
    assert set(models) == {
        f"dtmi:factorypulse:{n};1"
        for n in ("Organization", "Factory", "Department", "ProductionLine", "Machine", "Sensor")
    }
    assert all(m["@context"] == "dtmi:dtdl:context;3" and m["@type"] == "Interface" for m in models.values())
    rel_names = {c["name"] for m in models.values() for c in m["contents"] if c["@type"] == "Relationship"}
    twins = {t["$dtId"]: t for t in doc["twins"]}
    assert all(t["$metadata"]["$model"] in models for t in twins.values())
    assert any(t["$metadata"]["$model"].endswith("Sensor;1") for t in twins.values())
    for rel in doc["relationships"]:
        assert rel["$sourceId"] in twins and rel["$targetId"] in twins and rel["$relationshipName"] in rel_names
    assert {r["$relationshipName"] for r in doc["relationships"]} >= {"contains", "feeds", "instruments"}
    # A line-scoped export holds only that line's twins (no context-only ancestors).
    tech = client.get(f"{API}/twin/export", headers=auth("maintenance_technician")).json()
    assert {t["$metadata"]["$model"].split(":")[2] for t in tech["twins"]} == {
        "ProductionLine;1",
        "Machine;1",
        "Sensor;1",
    }
