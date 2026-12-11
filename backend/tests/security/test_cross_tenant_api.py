"""Cross-tenant isolation through the public API: org B must never read, change or reference org A data.
Foreign ids answer 404 (not 403), so the existence of other tenants' resources is not disclosed."""

from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import first_id

pytestmark = pytest.mark.db

A, B = "acme-precision", "borealis-components"
ASSET_PATHS = ["factories", "departments", "lines", "machine-models", "machines", "sensors"]


@pytest.fixture(scope="module")
def acme_ids(client: Any, auth: Callable[..., dict[str, str]]) -> dict[str, str]:
    h = auth("org_admin", A)
    return {p: first_id(client, h, p) for p in ASSET_PATHS}


@pytest.mark.parametrize("path", ASSET_PATHS)
def test_get_foreign_asset_is_404(
    client: Any, auth: Callable[..., dict[str, str]], acme_ids: dict[str, str], path: str
) -> None:
    r = client.get(f"/api/v1/{path}/{acme_ids[path]}", headers=auth("org_admin", B))
    assert r.status_code == 404
    assert r.headers["content-type"] == "application/problem+json"


@pytest.mark.parametrize("path", ASSET_PATHS)
def test_list_never_contains_foreign_rows(client: Any, auth: Callable[..., dict[str, str]], path: str) -> None:
    h = auth("org_admin", B)
    me = client.get("/api/v1/me", headers=h).json()["organization"]["id"]
    cursor, seen = None, 0
    while True:
        r = client.get(f"/api/v1/{path}", headers=h, params={"limit": 200, **({"cursor": cursor} if cursor else {})})
        assert r.status_code == 200
        body = r.json()
        assert {item["organization_id"] for item in body["items"]} <= {me}
        seen += len(body["items"])
        cursor = body["next_cursor"]
        if not cursor:
            break
    assert seen > 0


@pytest.mark.parametrize("path", ["factories", "machines", "sensors"])
def test_patch_and_archive_foreign_asset_is_404(
    client: Any, auth: Callable[..., dict[str, str]], acme_ids: dict[str, str], path: str
) -> None:
    h = {**auth("org_admin", B), "If-Match": '"1"'}
    assert client.patch(f"/api/v1/{path}/{acme_ids[path]}", headers=h, json={"notes": "pwned"}).status_code == 404
    assert client.delete(f"/api/v1/{path}/{acme_ids[path]}", headers=h).status_code == 404


def test_create_under_foreign_parent_is_404(
    client: Any, auth: Callable[..., dict[str, str]], acme_ids: dict[str, str]
) -> None:
    h = auth("org_admin", B)
    r = client.post(
        "/api/v1/departments",
        headers=h,
        json={"factory_id": acme_ids["factories"], "code": "X", "name": "Sneaky"},
    )
    assert r.status_code == 404


def test_create_machine_with_foreign_model_is_404(
    client: Any, auth: Callable[..., dict[str, str]], acme_ids: dict[str, str]
) -> None:
    h = auth("org_admin", B)
    own_line = first_id(client, h, "lines")
    r = client.post(
        "/api/v1/machines",
        headers=h,
        json={
            "line_id": own_line,
            "machine_model_id": acme_ids["machine-models"],
            "asset_tag": "X-1",
            "name": "X",
            "line_position": 99,
        },
    )
    assert r.status_code == 404


def test_foreign_ancestor_filter_is_404(
    client: Any, auth: Callable[..., dict[str, str]], acme_ids: dict[str, str]
) -> None:
    r = client.get("/api/v1/machines", headers=auth("org_admin", B), params={"factory_id": acme_ids["factories"]})
    assert r.status_code == 404


def test_users_and_assignments_are_isolated(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    h = auth("org_admin", B)
    foreign_user = user_of("plant_manager", A)["user_id"]
    assert client.get(f"/api/v1/users/{foreign_user}", headers=h).status_code == 404
    assert client.get(f"/api/v1/users/{foreign_user}/role-assignments", headers=h).status_code == 404
    assert (
        client.patch(
            f"/api/v1/users/{foreign_user}", headers={**h, "If-Match": '"1"'}, json={"status": "DISABLED"}
        ).status_code
        == 404
    )
    emails = [u["email"] for u in client.get("/api/v1/users", headers=h, params={"limit": 200}).json()["items"]]
    assert emails and not any(e.endswith("@acmeprecision.example") for e in emails)
    foreign_assignment = client.get(
        f"/api/v1/users/{foreign_user}/role-assignments", headers=auth("org_admin", A)
    ).json()[0]["id"]
    assert client.delete(f"/api/v1/role-assignments/{foreign_assignment}", headers=h).status_code == 404


def test_cannot_assign_role_on_foreign_scope(
    client: Any,
    auth: Callable[..., dict[str, str]],
    user_of: Callable[..., dict[str, Any]],
    acme_ids: dict[str, str],
) -> None:
    own_user = user_of("data_analyst", B)["user_id"]
    r = client.post(
        f"/api/v1/users/{own_user}/role-assignments",
        headers=auth("org_admin", B),
        json={"role_key": "plant_manager", "scope_type": "FACTORY", "scope_id": acme_ids["factories"]},
    )
    assert r.status_code == 404


def test_audit_log_is_isolated(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    client.post(
        "/api/v1/machine-models",
        headers=auth("org_admin", A),
        json={"manufacturer": "Iso", "model": "Audit-Probe", "machine_type": "CNC", "operating_profile": {}},
    )
    events = client.get("/api/v1/audit-events", headers=auth("auditor", B), params={"limit": 200}).json()["items"]
    assert not any(e["details"].get("after", {}).get("model") == "Audit-Probe" for e in events)


# ---------------------------------------------------------------- M5 operations domains

# (list path, detail path template, extra list params). The executive reads all of them, org-wide.
OPS = [
    ("production-orders", "production-orders/{}", {}),
    ("quality-inspections", "quality-inspections/{}", {}),
    ("defects", "defects/{}", {}),
    ("suppliers", "suppliers/{}", {}),
    ("purchase-orders", "purchase-orders/{}", {}),
    ("inventory", "inventory/{}", {}),
]


@pytest.mark.parametrize(("path", "detail", "params"), OPS)
def test_operations_resources_are_isolated(
    client: Any, auth: Callable[..., dict[str, str]], path: str, detail: str, params: dict[str, Any]
) -> None:
    a, b = auth("executive", A), auth("executive", B)
    ours = {i["id"] for i in client.get(f"/api/v1/{path}", headers=a, params={"limit": 200, **params}).json()["items"]}
    theirs = {
        i["id"] for i in client.get(f"/api/v1/{path}", headers=b, params={"limit": 200, **params}).json()["items"]
    }
    assert ours and theirs and not ours & theirs
    foreign = next(iter(ours))
    r = client.get(f"/api/v1/{detail.format(foreign)}", headers=b)
    assert r.status_code == 404 and r.headers["content-type"] == "application/problem+json"


def test_operations_writes_cannot_reference_foreign_rows(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    a = auth("supply_chain_manager", A)
    item = client.get("/api/v1/inventory", headers=a, params={"limit": 1}).json()["items"][0]
    order = client.get("/api/v1/production-orders", headers=auth("executive", A), params={"limit": 1}).json()["items"][
        0
    ]
    b_scm = auth("supply_chain_manager", B)
    r = client.post(
        "/api/v1/inventory-adjustments",
        headers=b_scm,
        json={"inventory_item_id": item["id"], "quantity_delta": 1, "reason": "cross-tenant probe"},
    )
    assert r.status_code == 404
    r = client.post(
        "/api/v1/purchase-requests",
        headers=b_scm,
        json={
            "supplier_id": item["preferred_supplier_id"],
            "factory_id": item["factory_id"],
            "lines": [{"inventory_item_id": item["id"], "quantity": 1}],
            "reason": "cross-tenant probe",
        },
    )
    assert r.status_code == 404
    r = client.post(
        "/api/v1/schedule-changes",
        headers=auth("plant_manager", B),
        json={"production_order_id": order["id"], "new_priority": 1, "reason": "cross-tenant probe"},
    )
    assert r.status_code == 404
    pareto = client.get("/api/v1/defects/pareto", headers=auth("executive", B), params={"group_by": "supplier"})
    assert pareto.status_code == 200
    ours = {s["id"] for s in client.get("/api/v1/suppliers", headers=auth("executive", A)).json()["items"]}
    assert not {row["key"] for row in pareto.json()} & ours


# ---------------------------------------------------------------- M7 dashboards and digital twin


def test_twin_and_dashboards_are_isolated(
    client: Any, auth: Callable[..., dict[str, str]], acme_ids: dict[str, str]
) -> None:
    a, b = auth("executive", A), auth("executive", B)
    ours = {n["id"] for n in client.get("/api/v1/twin/graph", headers=a).json()["nodes"]}
    theirs_graph = client.get("/api/v1/twin/graph", headers=b).json()
    theirs = {n["id"] for n in theirs_graph["nodes"]}
    assert ours and theirs and not ours & theirs
    assert not {e["source"] for e in theirs_graph["edges"]} & ours
    export = client.get("/api/v1/twin/export", headers=b).json()
    assert not {t["$dtId"] for t in export["twins"]} & ours
    for root in (acme_ids["factories"], acme_ids["lines"]):
        for path in ("/api/v1/twin/graph", "/api/v1/twin/export"):
            r = client.get(path, headers=b, params={"root": root})
            assert r.status_code == 404 and r.headers["content-type"] == "application/problem+json"
    r = client.get("/api/v1/dashboards/summary", headers=b, params={"factory_id": acme_ids["factories"]})
    assert r.status_code == 404
    summary = client.get("/api/v1/dashboards/summary", headers=b).json()
    assert not {row["key"] for row in summary["production"]["breakdown"]} & ours
    assert not {m["machine_id"] for m in summary["fleet"]["worst"]} & ours


# ---------------------------------------------------------------- M8 administration


def test_administration_is_isolated(client: Any, auth: Callable[..., dict[str, str]], database: dict[str, str]) -> None:
    from tests.agent_support import owner_exec

    owner_exec(database, "DELETE FROM simulator_runs")
    try:
        a, b = auth("org_admin", A), auth("org_admin", B)
        run = client.post("/api/v1/simulator/runs", headers=a, json={"scenario": "healthy"}).json()
        for method, path in (("get", f"simulator/runs/{run['id']}"), ("post", f"simulator/runs/{run['id']}/stop")):
            r = getattr(client, method)(f"/api/v1/{path}", headers=b)
            assert r.status_code == 404 and r.headers["content-type"] == "application/problem+json"
        assert run["id"] not in {x["id"] for x in client.get("/api/v1/simulator/runs", headers=b).json()["items"]}
        tech = client.get("/api/v1/technicians", headers=auth("maintenance_manager", A)).json()[0]
        assert client.patch(f"/api/v1/technicians/{tech['id']}", headers=b, json={"available": True}).status_code == 404
        users_a = {u["id"] for u in client.get("/api/v1/users", headers=a, params={"limit": 200}).json()["items"]}
        events_b = client.get("/api/v1/audit-events", headers=b, params={"limit": 200}).json()["items"]
        assert not {e["actor_id"] for e in events_b} & users_a
        assert not {e["resource_id"] for e in events_b} & {run["id"]}
    finally:
        owner_exec(database, "DELETE FROM simulator_runs")
