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
