"""M5 operations domains through the API: production, quality, supply, the ERP/MES feed, the three new approval
types end to end (request → decision rules → executor), business-rule incidents and OEE rollups."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from factorypulse.bus.postgres import PgConsumer
from factorypulse.core.config import Settings
from factorypulse.incidents import business
from factorypulse.incidents.rollups import rollup_all
from factorypulse.stream.runner import worker_sessionmaker
from tests.agent_support import decide, owner_exec, run_executor

pytestmark = pytest.mark.db
API = "/api/v1"
Auth = Callable[..., dict[str, str]]


def run_business_rules(settings: Settings) -> int:
    async def main() -> int:
        sm = worker_sessionmaker(settings)
        try:
            return await PgConsumer(sm, business.QUEUE, business.handle_signal, base_backoff_s=0).drain()
        finally:
            await sm.kw["bind"].dispose()

    return asyncio.run(main())


@pytest.fixture(scope="module")
def plant(client: Any, auth: Auth, database: dict[str, str]) -> dict[str, Any]:
    """Factory 0 of acme-precision (the demo plant/production/quality managers' scope)."""
    owner_exec(database, "DELETE FROM bus_messages WHERE queue = 'business-rules'")
    roles = client.get(f"{API}/me", headers=auth("plant_manager")).json()["roles"]
    factory_id = next(r["scope_id"] for r in roles if r["scope_type"] == "FACTORY")
    code = owner_exec(database, "SELECT code FROM factories WHERE id = %s", (factory_id,))[0][0]
    return {"factory_id": factory_id, "code": code}


def _items(client: Any, h: dict[str, str], **params: Any) -> list[dict[str, Any]]:
    r = client.get(f"{API}/inventory", headers=h, params={"limit": 200, **params})
    assert r.status_code == 200, r.text
    return r.json()["items"]  # type: ignore[no-any-return]


def _item(client: Any, h: dict[str, str], factory_id: str, sku: str) -> dict[str, Any]:
    return next(i for i in _items(client, h, factory_id=factory_id) if i["sku"] == sku)


def _feed(client: Any, auth: Auth, data: dict[str, Any], source: str = "ERP", event_id: str | None = None) -> Any:
    return client.post(
        f"{API}/integrations/erp/events",
        headers=auth("erp_integration"),
        json={"source": source, "event_id": event_id or str(uuid.uuid4()), "data": data},
    )


# ------------------------------------------------------------------ reads and scope


def test_production_orders_are_scoped_to_the_factory(client: Any, auth: Auth, plant: dict[str, Any]) -> None:
    mine = client.get(f"{API}/production-orders", headers=auth("production_manager"), params={"limit": 200}).json()
    every = client.get(f"{API}/production-orders", headers=auth("executive"), params={"limit": 200}).json()
    assert mine["items"] and len(every["items"]) > len(mine["items"])
    lines = {o["line_id"] for o in mine["items"]}
    factory_lines = {
        r["id"] for r in client.get(f"{API}/lines", headers=auth("executive"), params={"limit": 200}).json()["items"]
    }
    assert lines <= factory_lines
    order = next(o for o in mine["items"] if o["status"] == "COMPLETED")
    batches = client.get(f"{API}/production-orders/{order['id']}/batches", headers=auth("production_manager"))
    assert batches.status_code == 200 and len(batches.json()) == 3
    other_org = client.get(
        f"{API}/production-orders/{order['id']}", headers=auth("executive", org="borealis-components")
    )
    assert other_org.status_code == 404


def test_quality_reads_and_pareto(client: Any, auth: Auth) -> None:
    h = auth("quality_manager")
    page = client.get(f"{API}/quality-inspections", headers=h).json()
    assert page["items"] and all(0 <= i["defect_rate"] <= 1 for i in page["items"])
    detail = client.get(f"{API}/quality-inspections/{page['items'][0]['id']}", headers=h).json()
    assert detail["defects"] is not None
    pareto = client.get(f"{API}/defects/pareto", headers=h, params={"group_by": "category"}).json()
    assert pareto and pareto[-1]["cumulative_share"] == pytest.approx(1.0, abs=1e-3)
    assert [r["defect_units"] for r in pareto] == sorted((r["defect_units"] for r in pareto), reverse=True)
    assert client.get(f"{API}/defects/pareto", headers=auth("maintenance_technician")).status_code == 200
    # No quality_inspection:read: lists are scope-filtered (empty), as for every other resource.
    none = client.get(f"{API}/quality-inspections", headers=auth("supply_chain_manager"))
    assert none.status_code == 200 and none.json()["items"] == []
    one = page["items"][0]["id"]
    assert client.get(f"{API}/quality-inspections/{one}", headers=auth("supply_chain_manager")).status_code == 404


def test_supply_reads_and_healthy_baseline(client: Any, auth: Auth, plant: dict[str, Any]) -> None:
    h = auth("supply_chain_manager")
    suppliers = client.get(f"{API}/suppliers", headers=h).json()["items"]
    assert len(suppliers) == 8 and {s["status"] for s in suppliers} == {"ACTIVE"}
    perf = client.get(f"{API}/suppliers/{suppliers[0]['id']}/performance", headers=h)
    assert perf.status_code == 200, perf.text
    pos = client.get(f"{API}/purchase-orders", headers=h, params={"open_only": True}).json()["items"]
    assert pos and {p["status"] for p in pos} == {"SENT"}
    po = client.get(f"{API}/purchase-orders/{pos[0]['id']}", headers=h).json()
    assert po["lines"]
    assert client.get(f"{API}/inventory/at-risk", headers=h).json() == []  # seed is healthy
    assert client.get(f"{API}/inventory", headers=auth("data_analyst")).status_code == 200


# ------------------------------------------------------------------ ERP / MES feed


def test_feed_is_service_only_and_idempotent(client: Any, auth: Auth, plant: dict[str, Any]) -> None:
    data = {"type": "inventory.issued", "factory_code": plant["code"], "sku": "PK-CTN-M", "quantity": 10}
    human = client.post(
        f"{API}/integrations/erp/events",
        headers=auth("org_admin"),
        json={"source": "ERP", "event_id": "x-1", "data": data},
    )
    assert human.status_code == 403
    event_id = str(uuid.uuid4())
    before = _item(client, auth("supply_chain_manager"), plant["factory_id"], "PK-CTN-M")["quantity_on_hand"]
    first = _feed(client, auth, data, event_id=event_id)
    assert first.status_code == 201, first.text
    again = _feed(client, auth, data, event_id=event_id)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["result"] == first.json()["result"]
    after = _item(client, auth("supply_chain_manager"), plant["factory_id"], "PK-CTN-M")["quantity_on_hand"]
    assert after == before - 10
    wrong_source = _feed(client, auth, data, source="MES")
    assert wrong_source.status_code == 422
    bad = _feed(client, auth, {"type": "inventory.issued", "factory_code": plant["code"], "sku": "NOPE", "quantity": 1})
    assert bad.status_code == 404


def test_feed_cannot_overdraw_stock(client: Any, auth: Auth, plant: dict[str, Any]) -> None:
    r = _feed(
        client,
        auth,
        {"type": "inventory.issued", "factory_code": plant["code"], "sku": "SP-SPN-BRG", "quantity": 1_000_000},
    )
    assert r.status_code in (409, 422), r.text


# ------------------------------------------------------------------ approvals end to end


def test_schedule_change_end_to_end(client: Any, auth: Auth, settings: Settings) -> None:
    pm = auth("production_manager")
    orders = client.get(f"{API}/production-orders", headers=pm, params={"status": "PLANNED", "limit": 200}).json()
    order = orders["items"][0]
    start = datetime.fromisoformat(order["planned_start"]) + timedelta(hours=2)
    r = client.post(
        f"{API}/schedule-changes",
        headers=pm,
        json={
            "production_order_id": order["id"],
            "new_planned_start": start.isoformat(),
            "new_priority": 2,
            "reason": "Pull forward after the press repair",
        },
    )
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["action_type"] == "SCHEDULE_CHANGE" and req["target_type"] == "production_order"
    assert decide(client, pm, req["id"]).status_code == 409  # separation of duties
    approved = decide(client, auth("plant_manager"), req["id"])
    assert approved.status_code == 200, approved.text
    run_executor(settings)
    done = client.get(f"{API}/approvals/{req['id']}", headers=pm).json()
    assert done["status"] == "EXECUTED", done
    after = client.get(f"{API}/production-orders/{order['id']}", headers=pm).json()
    assert datetime.fromisoformat(after["planned_start"]) == start and after["priority"] == 2
    assert after["version"] == order["version"] + 1


def test_schedule_change_past_due_needs_a_plant_manager(client: Any, auth: Auth) -> None:
    pm = auth("production_manager")
    orders = client.get(f"{API}/production-orders", headers=pm, params={"status": "RELEASED", "limit": 200}).json()
    order = orders["items"][0]
    late = datetime.fromisoformat(order["due_at"]) + timedelta(days=2)
    r = client.post(
        f"{API}/schedule-changes",
        headers=pm,
        json={"production_order_id": order["id"], "new_planned_start": late.isoformat(), "reason": "Material late"},
    )
    assert r.status_code == 201, r.text
    req = r.json()
    assert "due date" in req["policy"]["senior_reason"]
    detail = client.get(f"{API}/approvals/{req['id']}", headers=auth("plant_manager")).json()
    assert detail["can_approve"] is True
    reject = decide(client, auth("plant_manager"), req["id"], "REJECT", "Find another slot")
    assert reject.status_code == 200 and reject.json()["status"] == "REJECTED"


def test_purchase_request_end_to_end(client: Any, auth: Auth, settings: Settings, plant: dict[str, Any]) -> None:
    scm = auth("supply_chain_manager")
    item = _item(client, scm, plant["factory_id"], "CP-BRG-6204")
    supplier = item["preferred_supplier_id"]
    r = client.post(
        f"{API}/purchase-requests",
        headers=scm,
        json={
            "supplier_id": supplier,
            "factory_id": plant["factory_id"],
            "lines": [{"inventory_item_id": item["id"], "quantity": 2000}],
            "reason": "Top up bearings ahead of the line 2 build",
        },
    )
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["amount"] == pytest.approx(2000 * item["unit_cost"]) and req["required_approvals"] == 1
    assert decide(client, auth("plant_manager"), req["id"]).status_code == 200
    run_executor(settings)
    detail = client.get(f"{API}/approvals/{req['id']}", headers=scm).json()
    assert detail["status"] == "EXECUTED" and detail["purchase_order_id"], detail
    po = client.get(f"{API}/purchase-orders/{detail['purchase_order_id']}", headers=scm).json()
    assert po["status"] == "APPROVED" and po["approval_request_id"] == req["id"]
    assert po["lines"][0]["quantity"] == 2000


def test_purchase_above_limits_needs_two_approvers_with_enough_authority(
    client: Any, auth: Auth, settings: Settings, plant: dict[str, Any]
) -> None:
    scm = auth("supply_chain_manager")
    item = _item(client, scm, plant["factory_id"], "RM-STL-4140")

    def request(quantity: float) -> dict[str, Any]:
        r = client.post(
            f"{API}/purchase-requests",
            headers=scm,
            json={
                "supplier_id": item["preferred_supplier_id"],
                "factory_id": plant["factory_id"],
                "lines": [{"inventory_item_id": item["id"], "quantity": quantity}],
                "reason": "Quarterly bar stock buy",
            },
        )
        assert r.status_code == 201, r.text
        return r.json()  # type: ignore[no-any-return]

    mid = request(15_000)  # 42,000 at 2.80: above the requester's 25k limit → two approvers
    assert mid["required_approvals"] == 2
    assert decide(client, auth("plant_manager"), mid["id"]).status_code == 200
    assert client.get(f"{API}/approvals/{mid['id']}", headers=scm).json()["status"] == "PENDING"
    assert decide(client, auth("org_admin"), mid["id"]).status_code == 200
    run_executor(settings)
    assert client.get(f"{API}/approvals/{mid['id']}", headers=scm).json()["status"] == "EXECUTED"

    big = request(100_000)  # 280,000: above the plant manager's 250k limit
    detail = client.get(f"{API}/approvals/{big['id']}", headers=auth("plant_manager")).json()
    assert detail["can_approve"] is False and "approval limit" in detail["cannot_approve_reason"]
    assert decide(client, auth("plant_manager"), big["id"]).status_code in (403, 409)
    assert decide(client, auth("org_admin"), big["id"]).status_code == 200
    assert client.get(f"{API}/approvals/{big['id']}", headers=scm).json()["status"] == "PENDING"


def test_inventory_adjustment_end_to_end(
    client: Any, auth: Auth, settings: Settings, plant: dict[str, Any], database: dict[str, str]
) -> None:
    scm = auth("supply_chain_manager")
    item = _item(client, scm, plant["factory_id"], "CP-FST-M8")
    r = client.post(
        f"{API}/inventory-adjustments",
        headers=scm,
        json={"inventory_item_id": item["id"], "quantity_delta": -500, "reason": "Cycle count variance"},
    )
    assert r.status_code == 201, r.text
    req = r.json()
    assert req["required_approvals"] == 1 and req["amount"] == pytest.approx(60.0)
    assert decide(client, auth("plant_manager"), req["id"]).status_code == 200
    run_executor(settings)
    detail = client.get(f"{API}/approvals/{req['id']}", headers=scm).json()
    assert detail["status"] == "EXECUTED" and detail["inventory_movement_id"], detail
    after = _item(client, scm, plant["factory_id"], "CP-FST-M8")
    assert after["quantity_on_hand"] == item["quantity_on_hand"] - 500
    moves = client.get(f"{API}/inventory/{item['id']}/movements", headers=scm).json()["items"]
    assert moves[0]["movement_type"] == "ADJUSTMENT" and moves[0]["approval_request_id"] == req["id"]

    # Above the value limit: two approvers, one of them a plant manager. Give the org admin a second
    # supply-chain role so the plant has two people who may approve.
    big = client.post(
        f"{API}/inventory-adjustments",
        headers=scm,
        json={"inventory_item_id": item["id"], "quantity_delta": 50_000, "reason": "Found pallets in bay 4"},
    ).json()
    assert big["required_approvals"] == 2 and big["policy"]["senior_roles"]
    owner_exec(
        database,
        """INSERT INTO role_assignments (id, organization_id, user_id, role_key, scope_type, scope_id, scope_path)
           SELECT gen_random_uuid(), ra.organization_id, ra.user_id, 'supply_chain_manager', 'FACTORY', f.id,
                  f.scope_path
           FROM role_assignments ra JOIN factories f ON f.id = %s
           WHERE ra.role_key = 'org_admin' AND ra.organization_id = f.organization_id""",
        (plant["factory_id"],),
    )
    try:
        admin = auth("org_admin")
        assert decide(client, admin, big["id"]).status_code == 200  # first approval: no senior needed yet
        assert decide(client, auth("plant_manager"), big["id"]).status_code == 200
        run_executor(settings)
        assert client.get(f"{API}/approvals/{big['id']}", headers=scm).json()["status"] == "EXECUTED"
    finally:
        owner_exec(
            database,
            "DELETE FROM role_assignments WHERE role_key = 'supply_chain_manager' AND scope_type = 'FACTORY'",
        )


# ------------------------------------------------------------------ business rules


def test_defect_spike_opens_a_quality_incident_naming_the_lot_and_supplier(
    client: Any, auth: Auth, settings: Settings, database: dict[str, str]
) -> None:
    pm = auth("production_manager")
    order = client.get(f"{API}/production-orders", headers=pm, params={"status": "IN_PROGRESS", "limit": 1}).json()[
        "items"
    ][0]
    batch = next(b for b in client.get(f"{API}/production-orders/{order['id']}/batches", headers=pm).json())
    sku, lot_number, supplier_code = owner_exec(
        database,
        """SELECT i.sku, l.lot_number, s.code FROM batch_material_lots u
           JOIN material_lots l ON l.id = u.lot_id JOIN inventory_items i ON i.id = l.inventory_item_id
           JOIN suppliers s ON s.id = l.supplier_id
           WHERE u.batch_id = %s AND i.item_type = 'RAW_MATERIAL'""",
        (batch["id"],),
    )[0]
    now = datetime.now(UTC)
    for n in range(3):
        r = _feed(
            client,
            auth,
            {
                "type": "inspection.recorded",
                "batch_number": batch["batch_number"],
                "sample_size": 80,
                "defective_units": 24,
                "result": "FAIL",
                "inspected_at": (now - timedelta(minutes=30 - n)).isoformat(),
                "defects": [
                    {
                        "defect_code": "MAT-INCLUSION",
                        "category": "MATERIAL",
                        "severity": "MAJOR",
                        "quantity": 24,
                        "sku": sku,
                        "lot_number": lot_number,
                    }
                ],
            },
            source="MES",
        )
        assert r.status_code == 201, r.text
    assert run_business_rules(settings) >= 3
    incidents = client.get(f"{API}/incidents", headers=auth("quality_manager"), params={"limit": 50}).json()["items"]
    quality = [i for i in incidents if i.get("category") == "QUALITY" and i["line_id"] == batch["line_id"]]
    assert len(quality) == 1, incidents
    detail = client.get(f"{API}/incidents/{quality[0]['id']}", headers=auth("quality_manager")).json()
    assert detail["details"]["top_defect_codes"][0]["defect_code"] == "MAT-INCLUSION"
    assert detail["details"]["top_lot"]["lot_number"] == lot_number
    assert detail["details"]["top_lot"]["supplier_code"] == supplier_code
    assert quality[0]["severity"] in ("HIGH", "CRITICAL")
    # Another bad inspection updates the same incident rather than opening a second one.
    r = _feed(
        client,
        auth,
        {
            "type": "inspection.recorded",
            "batch_number": batch["batch_number"],
            "sample_size": 80,
            "defective_units": 30,
            "result": "FAIL",
            "inspected_at": (now - timedelta(minutes=5)).isoformat(),
        },
        source="MES",
    )
    assert r.status_code == 201
    run_business_rules(settings)
    incidents = client.get(f"{API}/incidents", headers=auth("quality_manager"), params={"limit": 50}).json()["items"]
    assert len([i for i in incidents if i.get("category") == "QUALITY" and i["line_id"] == batch["line_id"]]) == 1


def test_supplier_disruption_and_shortage_open_a_supply_incident(
    client: Any, auth: Auth, settings: Settings, plant: dict[str, Any]
) -> None:
    scm = auth("supply_chain_manager")
    resin = _item(client, scm, plant["factory_id"], "RM-PA66-GF30")
    supplier = client.get(f"{API}/suppliers/{resin['preferred_supplier_id']}", headers=scm).json()
    # The open resin order's supplier is disrupted: it no longer counts as reliable incoming stock ...
    r = _feed(
        client,
        auth,
        {"type": "supplier.status_changed", "supplier_code": supplier["code"], "status": "DISRUPTED", "note": "Fire"},
    )
    assert r.status_code == 201, r.text
    run_business_rules(settings)
    # ... and a large issue drains stock to under two days of cover.
    keep = resin["daily_usage"] * 1.5
    r = _feed(
        client,
        auth,
        {
            "type": "inventory.issued",
            "factory_code": plant["code"],
            "sku": "RM-PA66-GF30",
            "quantity": round(resin["quantity_on_hand"] - keep, 3),
        },
    )
    assert r.status_code == 201, r.text
    run_business_rules(settings)
    risks = client.get(f"{API}/inventory/at-risk", headers=scm, params={"factory_id": plant["factory_id"]}).json()
    resin_risk = next(x for x in risks if x["sku"] == "RM-PA66-GF30")
    assert resin_risk["severity"] == "CRITICAL"
    incidents = client.get(f"{API}/incidents", headers=scm, params={"limit": 50}).json()["items"]
    supply = [i for i in incidents if i.get("category") == "SUPPLY" and i["factory_id"] == plant["factory_id"]]
    assert len(supply) == 1 and supply[0]["severity"] == "CRITICAL"
    assert "RM-PA66-GF30" in supply[0]["title"]


# ------------------------------------------------------------------ rollups


def test_rollups_are_idempotent_and_count_batch_units(
    client: Any, auth: Auth, settings: Settings, database: dict[str, str]
) -> None:
    async def main() -> dict[uuid.UUID, int]:
        sm = worker_sessionmaker(settings)
        try:
            return await rollup_all(sm, lookback=timedelta(hours=48))
        finally:
            await sm.kw["bind"].dispose()

    first = asyncio.run(main())
    assert sum(first.values()) > 0
    hours_sql = "SELECT count(*), sum(units_produced) FROM production_metrics WHERE granularity = 'HOUR'"
    count = owner_exec(database, hours_sql)[0]
    periods = owner_exec(database, "SELECT count(*) FROM production_metrics WHERE granularity <> 'HOUR'")[0]
    asyncio.run(main())
    assert owner_exec(database, hours_sql)[0] == count
    assert owner_exec(database, "SELECT count(*) FROM production_metrics WHERE granularity <> 'HOUR'")[0] == periods
    batch_units = owner_exec(
        database,
        "SELECT sum(units_produced) FROM production_batches WHERE ended_at > now() - interval '49 hours'",
    )[0][0]
    assert count[1] == batch_units
    summary = client.get(f"{API}/production-metrics/summary", headers=auth("executive"), params={"group_by": "line"})
    assert summary.status_code == 200 and summary.json()
