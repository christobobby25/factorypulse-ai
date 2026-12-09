"""Privilege escalation, scope confinement and authentication edge cases."""

import uuid
from collections.abc import Callable
from typing import Any

import pytest

from tests.conftest import first_id

pytestmark = pytest.mark.db
A = "acme-precision"


def _assign(client: Any, headers: dict[str, str], user_id: str, **body: Any) -> Any:
    return client.post(f"/api/v1/users/{user_id}/role-assignments", headers=headers, json=body)


# ---------------------------------------------------------------- escalation


def test_org_admin_cannot_grant_platform_admin(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    org_id = client.get("/api/v1/me", headers=auth("org_admin")).json()["organization"]["id"]
    r = _assign(
        client,
        auth("org_admin"),
        user_of("data_analyst")["user_id"],
        role_key="platform_admin",
        scope_type="ORG",
        scope_id=org_id,
    )
    assert r.status_code == 403


def test_nobody_changes_their_own_assignments(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    me = client.get("/api/v1/me", headers=auth("org_admin")).json()
    r = _assign(
        client,
        auth("org_admin"),
        me["user"]["id"],
        role_key="auditor",
        scope_type="ORG",
        scope_id=me["organization"]["id"],
    )
    assert r.status_code == 403
    own = me["roles"][0]["id"]
    assert client.delete(f"/api/v1/role-assignments/{own}", headers=auth("org_admin")).status_code == 403


def test_non_admins_cannot_assign_roles(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    pm = client.get("/api/v1/me", headers=auth("plant_manager")).json()
    factory = next(r["scope_id"] for r in pm["roles"])
    # The technician works inside this plant manager's factory, so is visible to them (otherwise 404).
    r = _assign(
        client,
        auth("plant_manager"),
        user_of("maintenance_technician")["user_id"],
        role_key="maintenance_manager",
        scope_type="FACTORY",
        scope_id=factory,
    )
    assert r.status_code == 403
    r = _assign(
        client,
        auth("plant_manager"),
        user_of("data_analyst")["user_id"],
        role_key="maintenance_manager",
        scope_type="FACTORY",
        scope_id=factory,
    )
    assert r.status_code == 404  # out-of-scope user: existence not disclosed


def test_role_scope_type_is_enforced(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    factory = first_id(client, auth("org_admin"), "factories")
    r = _assign(
        client,
        auth("org_admin"),
        user_of("data_analyst")["user_id"],
        role_key="org_admin",
        scope_type="FACTORY",
        scope_id=factory,
    )
    assert r.status_code == 422


def test_org_admin_can_grant_and_revoke_scoped_role(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    target = user_of("data_analyst")["user_id"]
    line = first_id(client, auth("org_admin"), "lines")
    r = _assign(client, auth("org_admin"), target, role_key="production_manager", scope_type="LINE", scope_id=line)
    assert r.status_code == 201, r.text
    assert (
        _assign(
            client, auth("org_admin"), target, role_key="production_manager", scope_type="LINE", scope_id=line
        ).status_code
        == 409
    )
    assert client.delete(f"/api/v1/role-assignments/{r.json()['id']}", headers=auth("org_admin")).status_code == 204


@pytest.mark.parametrize("field", ["is_platform_admin", "organization_id", "id"])
def test_mass_assignment_is_rejected_on_user_create(
    client: Any, auth: Callable[..., dict[str, str]], field: str
) -> None:
    body = {
        "email": f"mass.{field}@acmeprecision.example",
        "display_name": "Mass",
        "entra_object_id": str(uuid.uuid4()),
        field: True if field == "is_platform_admin" else str(uuid.uuid4()),
    }
    assert client.post("/api/v1/users", headers=auth("org_admin"), json=body).status_code == 422


def test_mass_assignment_is_rejected_on_patch(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    factory = first_id(client, auth("org_admin"), "factories")
    r = client.patch(
        f"/api/v1/factories/{factory}",
        headers={**auth("org_admin"), "If-Match": '"1"'},
        json={"organization_id": str(uuid.uuid4())},
    )
    assert r.status_code == 422


def test_user_cannot_disable_themselves(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    me = client.get("/api/v1/me", headers=auth("org_admin")).json()["user"]
    r = client.patch(
        f"/api/v1/users/{me['id']}",
        headers={**auth("org_admin"), "If-Match": f'"{me["version"]}"'},
        json={"status": "DISABLED"},
    )
    assert r.status_code == 403


def test_tenant_users_cannot_create_organizations(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    body = {
        "slug": "evil-corp",
        "name": "Evil",
        "first_admin": {"email": "e@evil.example", "display_name": "E", "entra_object_id": str(uuid.uuid4())},
    }
    assert client.post("/api/v1/organizations", headers=auth("org_admin"), json=body).status_code == 403


def test_platform_admin_cannot_read_tenant_business_data(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    h = auth("platform_admin", "factorypulse-platform")
    assert client.get("/api/v1/factories", headers=h).json()["items"] == []
    acme_factory = first_id(client, auth("org_admin"), "factories")
    assert client.get(f"/api/v1/factories/{acme_factory}", headers=h).status_code == 404


# ---------------------------------------------------------------- scope confinement


def test_second_plant_manager_cannot_see_first_factory(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    pm1 = client.get("/api/v1/me", headers=auth("plant_manager", A, 0)).json()
    factory0 = next(r["scope_id"] for r in pm1["roles"])
    machine0 = first_id(client, auth("plant_manager", A, 0), "machines", factory_id=factory0)
    h2 = auth("plant_manager", A, 1)
    assert client.get(f"/api/v1/factories/{factory0}", headers=h2).status_code == 404
    assert client.get(f"/api/v1/machines/{machine0}", headers=h2).status_code == 404
    visible = client.get("/api/v1/factories", headers=h2).json()["items"]
    assert [f["id"] for f in visible] != [factory0] and len(visible) == 1


def test_technician_confined_to_line_but_sees_ancestors(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    h = auth("maintenance_technician")
    line = next(r["scope_id"] for r in client.get("/api/v1/me", headers=h).json()["roles"])
    machines = client.get("/api/v1/machines", headers=h, params={"limit": 200}).json()["items"]
    assert len(machines) == 10 and {m["line_id"] for m in machines} == {line}
    assert len(client.get("/api/v1/factories", headers=h).json()["items"]) == 1
    lines = client.get("/api/v1/lines", headers=h, params={"limit": 200}).json()["items"]
    assert [x["id"] for x in lines] == [line]
    other_line = next(
        x["id"]
        for x in client.get("/api/v1/lines", headers=auth("org_admin"), params={"limit": 200}).json()["items"]
        if x["id"] != line
    )
    assert client.get(f"/api/v1/lines/{other_line}", headers=h).status_code == 404


def test_scoped_user_listing(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    """A factory-scoped Plant Manager sees users assigned inside their factory, not org-wide staff."""
    emails = {u["email"] for u in client.get("/api/v1/users", headers=auth("plant_manager")).json()["items"]}
    assert "maintenance.technician@acmeprecision.example" in emails
    assert "executive@acmeprecision.example" not in emails


# ---------------------------------------------------------------- authentication


def test_missing_token_is_401(client: Any) -> None:
    r = client.get("/api/v1/me")
    assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_unregistered_identity_is_401(client: Any) -> None:
    token = client.app_state.dev_issuer.issue(oid=uuid.uuid4(), email="ghost@nowhere.example")
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_expired_token_is_401(client: Any, user_of: Callable[..., dict[str, Any]]) -> None:
    u = user_of("org_admin")
    token = client.app_state.dev_issuer.issue(oid=u["oid"], email=u["email"], ttl_seconds=-120)
    assert client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_disabled_user_is_locked_out(client: Any, auth: Callable[..., dict[str, str]]) -> None:
    oid = uuid.uuid4()
    created = client.post(
        "/api/v1/users",
        headers=auth("org_admin"),
        json={
            "email": "temp.contractor@acmeprecision.example",
            "display_name": "Temp",
            "entra_object_id": str(oid),
        },
    )
    assert created.status_code == 201
    user = created.json()
    h = {"Authorization": f"Bearer {client.app_state.dev_issuer.issue(oid=oid, email=user['email'])}"}
    assert client.get("/api/v1/me", headers=h).status_code == 200
    r = client.patch(
        f"/api/v1/users/{user['id']}",
        headers={**auth("org_admin"), "If-Match": f'"{user["version"]}"'},
        json={"status": "DISABLED"},
    )
    assert r.status_code == 200
    assert client.get("/api/v1/me", headers=h).status_code == 401
