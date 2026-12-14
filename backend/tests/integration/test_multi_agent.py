"""M6: business incidents are investigated by the orchestrator and its specialists (playbook model, real database).

The business simulator injects a defect spike tied to a material lot, a supplier disruption and a material shortage.
Each HIGH/CRITICAL incident requests an orchestrator run; the orchestrator routes by category, hands off to
specialists as child runs, follows up where the evidence points, and merges one recovery plan. Only specialists
propose actions, and only as pending approval requests.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest
from sqlalchemy import create_engine

from factorypulse.core.config import Settings
from factorypulse.simulator import business
from tests.agent_support import clean, owner_exec, run_agents

pytestmark = pytest.mark.db
API = "/api/v1"
ORG = "borealis-components"


@pytest.fixture(scope="module")
def scenario(database: dict[str, str], settings: Settings) -> dict[str, Any]:
    clean(database)
    engine = create_engine(database["owner"])
    try:
        with engine.connect() as conn:
            world = business.load_world(conn, ORG)
    finally:
        engine.dispose()
    events, labels = business.generate(
        world, list(business.BusinessKind), seed=21, start=business.default_start(6), hours=6
    )
    result = asyncio.run(business.evaluate(settings, world, events, labels))
    assert result.summary()["recall"] == 1.0, result.summary()
    runs = run_agents(settings)
    return {"labels": labels, "incidents": result.incidents, "runs": runs}


def _runs(client: Any, h: dict[str, str], incident_id: str) -> list[dict[str, Any]]:
    items = client.get(f"{API}/agent-runs", headers=h, params={"incident_id": incident_id}).json()["items"]
    return [client.get(f"{API}/agent-runs/{r['id']}", headers=h).json() for r in items]


def _incident(scenario: dict[str, Any], category: str) -> dict[str, Any]:
    found = [i for i in scenario["incidents"] if i["category"] == category]
    assert found, f"no {category} incident"
    return found[0]


def test_every_serious_business_incident_is_investigated(
    scenario: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]]
) -> None:
    h = auth("org_admin", org=ORG)
    serious = [i for i in scenario["incidents"] if i["severity"] in ("HIGH", "CRITICAL")]
    assert serious and scenario["runs"] >= len(serious)
    for inc in serious:
        runs = _runs(client, h, str(inc["id"]))
        assert len(runs) == 1, inc["title"]  # top-level only; children are listed on the run
        run = runs[0]
        assert run["agent_key"] == "orchestrator" and run["trigger"] == "INCIDENT"
        assert run["status"] == "SUCCEEDED", run["error"]
        assert run["children"] and all(c["status"] == "SUCCEEDED" for c in run["children"])
        expected = {"QUALITY": "quality", "SUPPLY": "supply_chain", "PRODUCTION": "production"}[inc["category"]]
        assert run["output"]["findings"]["specialists_consulted"][0] == expected


def test_quality_incident_finds_the_lot_and_follows_up_with_supply_chain(
    scenario: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]], settings: Settings
) -> None:
    h = auth("org_admin", org=ORG)
    label = next(lb for lb in scenario["labels"] if lb.category == "QUALITY")
    inc = _incident(scenario, "QUALITY")
    if not _runs(client, h, str(inc["id"])):
        # Run after other tests, the line's window holds more healthy inspections and the spike opens at MEDIUM,
        # which queues no automatic run: investigate on request instead (any category may be investigated).
        r = client.post(f"{API}/incidents/{inc['id']}/investigate", headers=h)
        assert r.status_code == 202, r.text
        run_agents(settings)
    run = _runs(client, h, str(inc["id"]))[0]
    plan = run["output"]["findings"]
    assert plan["specialists_consulted"] == ["quality", "supply_chain"]
    top2 = " ".join(hyp["text"] for hyp in plan["root_cause_hypotheses"][:2])
    assert label.entity in top2 and str(label.supplier_code) in top2, top2
    # Quality proposes nothing; the supply follow-up assesses sourcing but does not buy (stock is not at risk).
    assert plan["actions"] == []
    quality = client.get(f"{API}/agent-runs/{run['children'][0]['id']}", headers=h).json()
    assert quality["agent_key"] == "quality" and quality["output"]["approval_request_ids"] == []
    corr = quality["output"]["findings"]["correlations"][0]
    assert label.entity in corr["text"] and corr["confidence"] >= 0.6
    steps = client.get(f"{API}/agent-runs/{quality['id']}/steps", headers=h).json()
    tools = {s["tool_key"] for s in steps if s["kind"] == "TOOL_CALL"}
    assert {"get_defect_pareto", "correlate_defects_with_lots", "search_knowledge"} <= tools


def test_supply_incident_proposes_purchases_away_from_the_disrupted_supplier(
    scenario: dict[str, Any], client: Any, auth: Callable[..., dict[str, str]], database: dict[str, str]
) -> None:
    h = auth("org_admin", org=ORG)
    supply_labels = [lb for lb in scenario["labels"] if lb.category == "SUPPLY"]
    inc_ids = {str(i["id"]) for i in scenario["incidents"] if i["category"] == "SUPPLY"}
    actions = []
    for incident_id in inc_ids:
        run = _runs(client, h, incident_id)[0]
        plan = run["output"]["findings"]
        assert plan["specialists_consulted"][0] == "supply_chain"
        assert all(a["proposed_by"] == "supply_chain" for a in plan["actions"])
        actions += plan["actions"]
    assert {a["action_type"] for a in actions} == {"PURCHASE_REQUEST"}
    proposals = [client.get(f"{API}/approvals/{a['approval_request_id']}", headers=h).json() for a in actions]
    assert all(p["status"] == "PENDING" and p["proposed_by_agent_run_id"] for p in proposals)
    bought = {}
    for p in proposals:
        line = p["payload"]["lines"][0]
        sku, supplier = owner_exec(
            database,
            "SELECT i.sku, s.code FROM inventory_items i, suppliers s WHERE i.id = %s AND s.id = %s",
            (line["inventory_item_id"], p["payload"]["supplier_id"]),
        )[0]
        bought[sku] = supplier
    for label in supply_labels:
        assert label.entity in bought, (label.kind, bought)
        if label.kind == business.BusinessKind.SUPPLIER_DISRUPTION.value:
            assert bought[label.entity] != label.supplier_code  # re-sourced
