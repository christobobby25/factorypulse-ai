"""Organizations, users, /me, catalog endpoints and audit chain verification."""

import uuid
from collections.abc import Callable
from typing import Any

import psycopg
import pytest

pytestmark = pytest.mark.db
API = "/api/v1"


def test_me_reports_scoped_roles_and_permissions(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    body = client.get(f"{API}/me", headers=auth("maintenance_manager")).json()
    assert body["organization"]["slug"] == "acme-precision"
    assert [r["role_key"] for r in body["roles"]] == ["maintenance_manager"]
    assert body["roles"][0]["scope_type"] == "FACTORY"
    assert "maintenance_work_order:approve" in body["permissions"] and "asset:delete" not in body["permissions"]


def test_platform_admin_bootstraps_an_organization(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    platform = auth("platform_admin", "factorypulse-platform")
    admin_oid = uuid.uuid4()
    r = client.post(
        f"{API}/organizations",
        headers=platform,
        json={
            "slug": "delta-metalworks",
            "name": "Delta Metalworks",
            "first_admin": {
                "email": "Admin@DeltaMetal.example",
                "display_name": "Delta Admin",
                "entra_object_id": str(admin_oid),
            },
        },
    )
    assert r.status_code == 201, r.text
    org = r.json()
    slugs = {o["slug"] for o in client.get(f"{API}/organizations", headers=platform).json()["items"]}
    assert {"acme-precision", "borealis-components", "delta-metalworks"} <= slugs

    token = client.app_state.dev_issuer.issue(oid=admin_oid, email="admin@deltametal.example")
    h = {"Authorization": f"Bearer {token}"}
    me = client.get(f"{API}/me", headers=h).json()
    assert me["organization"]["id"] == org["id"] and me["user"]["email"] == "admin@deltametal.example"
    assert [r["role_key"] for r in me["roles"]] == ["org_admin"]
    assert [o["slug"] for o in client.get(f"{API}/organizations", headers=h).json()["items"]] == ["delta-metalworks"]
    assert client.get(f"{API}/factories", headers=h).json()["items"] == []
    # the new org admin can build their plant immediately
    assert (
        client.post(
            f"{API}/factories",
            headers=h,
            json={"code": "DLT01", "name": "Delta One", "country": "CA", "timezone": "America/Toronto"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            f"{API}/organizations",
            headers=platform,
            json={
                "slug": "delta-metalworks",
                "name": "Again",
                "first_admin": {
                    "email": "x@y.example",
                    "display_name": "X",
                    "entra_object_id": str(uuid.uuid4()),
                },
            },
        ).status_code
        == 409
    )


def test_update_current_organization(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    h = auth("org_admin", "borealis-components")
    current = client.get(f"{API}/organizations/current", headers=h)
    r = client.patch(
        f"{API}/organizations/current",
        headers={**h, "If-Match": current.headers["etag"]},
        json={"name": "Borealis Components Oy"},
    )
    assert r.status_code == 200 and r.json()["name"] == "Borealis Components Oy"
    assert (
        client.patch(
            f"{API}/organizations/current",
            headers={**auth("plant_manager", "borealis-components"), "If-Match": r.headers["etag"]},
            json={"name": "x"},
        ).status_code
        == 403
    )
    assert (
        client.patch(
            f"{API}/organizations/current",
            headers={**h, "If-Match": r.headers["etag"]},
            json={"status": "SUSPENDED"},
        ).status_code
        == 422
    )


def test_user_lifecycle(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    h = auth("org_admin")
    created = client.post(
        f"{API}/users",
        headers=h,
        json={
            "email": "new.engineer@acmeprecision.example",
            "display_name": "New Engineer",
            "entra_object_id": str(uuid.uuid4()),
        },
    )
    assert created.status_code == 201
    uid = created.json()["id"]
    assert (
        client.post(
            f"{API}/users",
            headers=h,
            json={
                "email": "new.engineer@acmeprecision.example",
                "display_name": "Dup",
                "entra_object_id": str(uuid.uuid4()),
            },
        ).status_code
        == 409
    )
    found = client.get(f"{API}/users", headers=h, params={"q": "new.engineer"}).json()["items"]
    assert [u["id"] for u in found] == [uid]
    r = client.patch(f"{API}/users/{uid}", headers={**h, "If-Match": '"1"'}, json={"display_name": "Renamed"})
    assert r.status_code == 200 and r.json()["version"] == 2


def test_catalog_endpoints(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    roles = client.get(f"{API}/roles", headers=auth("org_admin")).json()
    assert len(roles) == 12  # incl. the erp_integration service role (M5)
    assert next(r for r in roles if r["key"] == "platform_admin")["assignable"] is False
    # 75: system_monitoring:execute was added in M9
    assert len(client.get(f"{API}/permissions", headers=auth("auditor")).json()) == 75
    assert client.get(f"{API}/roles", headers=auth("executive")).status_code == 404


def test_audit_chain_detects_tampering(
    client: Any, auth: Callable[..., dict[str, str]], owner_conn: psycopg.Connection[Any]
) -> None:
    h = auth("auditor", "borealis-components")
    admin = auth("org_admin", "borealis-components")
    client.post(
        f"{API}/factories",
        headers=admin,
        json={"code": "TMP01", "name": "Chain Test", "country": "FI", "timezone": "Europe/Helsinki"},
    )
    assert client.get(f"{API}/audit-events/verify", headers=h).json() == {
        "intact": True,
        "first_invalid_event_id": None,
    }
    org = client.get(f"{API}/me", headers=h).json()["organization"]["id"]
    victim = owner_conn.execute("SELECT min(id) FROM audit_events WHERE organization_id = %s", (org,)).fetchone()[0]  # type: ignore[index]
    owner_conn.execute("UPDATE audit_events SET outcome = 'ERROR' WHERE id = %s", (victim,))
    owner_conn.commit()  # simulate a privileged attacker editing history directly in the database
    try:
        assert client.get(f"{API}/audit-events/verify", headers=h).json() == {
            "intact": False,
            "first_invalid_event_id": victim,
        }
    finally:
        owner_conn.execute("UPDATE audit_events SET outcome = 'SUCCESS' WHERE id = %s", (victim,))
        owner_conn.commit()


def test_audit_pagination(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    h = auth("auditor")
    first = client.get(f"{API}/audit-events", headers=h, params={"limit": 2}).json()
    assert len(first["items"]) == 2 and first["next_cursor"]
    second = client.get(f"{API}/audit-events", headers=h, params={"limit": 2, "cursor": first["next_cursor"]}).json()
    assert first["items"][-1]["id"] > second["items"][0]["id"]


def test_health_endpoints(client: Any) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json()["database"] == "up"
    assert client.get("/healthz").headers["x-request-id"]
