"""The permission catalog must match the documented matrix (docs/architecture/03-rbac.md §3), and the API must
enforce it per role.

The documented table is parsed independently of permissions.yaml, so neither can drift without failing here.
"""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from factorypulse.authz.catalog import LETTER_TO_ACTION, get_catalog
from tests.conftest import first_id

DOC = Path(__file__).resolve().parents[3] / "docs" / "architecture" / "03-rbac.md"
DOC_ROLES = [
    "platform_admin",
    "org_admin",
    "plant_manager",
    "production_manager",
    "maintenance_manager",
    "maintenance_technician",
    "quality_manager",
    "supply_chain_manager",
    "data_analyst",
    "executive",
    "auditor",
]


def documented_matrix() -> dict[str, set[str]]:
    text = DOC.read_text()
    section = text.split("## 3. Permission matrix", 1)[1].split("**Condition notes**", 1)[0]
    perms: dict[str, set[str]] = {r: set() for r in DOC_ROLES}
    for line in section.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [c.strip() for c in line.strip("|").split("|")]
        resources = re.findall(r"`([a-z_]+)`", cells[0])
        if cells[0].startswith("`asset`"):
            resources = ["asset"]
        assert len(cells) == 1 + len(DOC_ROLES), line
        for role, cell in zip(DOC_ROLES, cells[1:], strict=True):
            letters = re.sub(r"[^RCUDAX]", "", re.sub(r"[¹²³⁴⁵⁶⁷⁸⁹⁰]+", "", cell))
            for resource in resources:
                perms[role] |= {f"{resource}:{LETTER_TO_ACTION[c]}" for c in letters}
    return perms


@pytest.mark.parametrize("role", DOC_ROLES)
def test_catalog_matches_documented_matrix(role: str) -> None:
    documented = documented_matrix()[role]
    implemented = set(get_catalog().roles[role].permissions)
    assert implemented == documented, {
        "missing_in_yaml": sorted(documented - implemented),
        "extra_in_yaml": sorted(implemented - documented),
    }


# ---------------------------------------------------------------- API enforcement per role (db)

TENANT_ROLES = DOC_ROLES[1:]
CAN_CREATE_DEPARTMENT_IN_FACTORY_0 = {"org_admin", "plant_manager"}
CAN_UPDATE_MACHINE_NOTES = {"org_admin", "plant_manager", "maintenance_manager"}
CAN_ARCHIVE = {"org_admin"}
CAN_READ_ASSETS = set(TENANT_ROLES)


@pytest.fixture(scope="module")
def targets(client: Any, auth: Callable[..., dict[str, str]]) -> dict[str, str]:
    h = auth("org_admin")
    me = client.get("/api/v1/me", headers=auth("plant_manager")).json()
    factory0 = next(r["scope_id"] for r in me["roles"] if r["role_key"] == "plant_manager")
    # A machine on the technician's line: inside every factory-0 role's scope, so outcomes are 200/403, not 404.
    tech_line = next(
        r["scope_id"] for r in client.get("/api/v1/me", headers=auth("maintenance_technician")).json()["roles"]
    )
    machine = first_id(client, h, "machines", line_id=tech_line)
    return {"factory0": factory0, "machine": machine}


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_read_assets(client: Any, auth: Callable[..., dict[str, str]], targets: dict[str, str], role: str) -> None:
    r = client.get(f"/api/v1/factories/{targets['factory0']}", headers=auth(role))
    assert (r.status_code == 200) is (role in CAN_READ_ASSETS)


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_create_factory_requires_org_scope(client: Any, auth: Callable[..., dict[str, str]], role: str) -> None:
    r = client.post(
        "/api/v1/factories",
        headers=auth(role),
        json={"code": f"T-{role[:12]}", "name": "Matrix Test", "country": "US", "timezone": "UTC"},
    )
    assert r.status_code == (201 if role == "org_admin" else 403), r.text


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_create_department(
    client: Any, auth: Callable[..., dict[str, str]], targets: dict[str, str], role: str
) -> None:
    r = client.post(
        "/api/v1/departments",
        headers=auth(role),
        json={"factory_id": targets["factory0"], "code": f"M-{role[:20]}", "name": "Matrix"},
    )
    assert r.status_code == (201 if role in CAN_CREATE_DEPARTMENT_IN_FACTORY_0 else 403), r.text


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_update_machine_notes(
    client: Any, auth: Callable[..., dict[str, str]], targets: dict[str, str], role: str
) -> None:
    path = f"/api/v1/machines/{targets['machine']}"
    version = client.get(path, headers=auth("org_admin")).headers["etag"]
    r = client.patch(path, headers={**auth(role), "If-Match": version}, json={"notes": f"checked by {role}"})
    assert r.status_code == (200 if role in CAN_UPDATE_MACHINE_NOTES else 403), r.text


@pytest.mark.db
def test_maintenance_manager_field_restriction(
    client: Any, auth: Callable[..., dict[str, str]], targets: dict[str, str]
) -> None:
    path = f"/api/v1/machines/{targets['machine']}"
    version = client.get(path, headers=auth("org_admin")).headers["etag"]
    h = {**auth("maintenance_manager"), "If-Match": version}
    r = client.patch(path, headers=h, json={"name": "Renamed by maintenance"})
    assert r.status_code == 403 and "criticality, notes" in r.json()["detail"]
    assert client.patch(path, headers=h, json={"criticality": "A"}).status_code == 200


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_archive_requires_delete(
    client: Any, auth: Callable[..., dict[str, str]], targets: dict[str, str], role: str
) -> None:
    created = client.post(
        "/api/v1/sensors",
        headers=auth("org_admin"),
        json={
            "machine_id": targets["machine"],
            "sensor_type": "VIBRATION",
            "ordinal": 50 + TENANT_ROLES.index(role),
            "unit": "mm/s",
            "sample_hz": 10,
        },
    )
    assert created.status_code == 201, created.text
    r = client.delete(f"/api/v1/sensors/{created.json()['id']}", headers={**auth(role), "If-Match": '"1"'})
    assert r.status_code == (200 if role in CAN_ARCHIVE else 403), r.text


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_audit_log_access(client: Any, auth: Callable[..., dict[str, str]], role: str) -> None:
    r = client.get("/api/v1/audit-events", headers=auth(role))
    assert r.status_code == (200 if role in {"org_admin", "auditor"} else 403)


@pytest.mark.db
def test_denials_are_audited(
    client: Any, auth: Callable[..., dict[str, str]], user_of: Callable[..., dict[str, Any]]
) -> None:
    client.post(
        "/api/v1/factories",
        headers=auth("executive"),
        json={"code": "DENY1", "name": "x", "country": "US", "timezone": "UTC"},
    )
    events = client.get(
        "/api/v1/audit-events",
        headers=auth("auditor"),
        params={"outcome": "DENIED", "actor_id": user_of("executive")["user_id"]},
    ).json()["items"]
    assert any(e["action"] == "asset:create" for e in events)


# ---------------------------------------------------------------- M8 administration


def _holds(role: str, permission: str) -> bool:
    return permission in get_catalog().roles[role].permissions


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_system_monitoring_access(client: Any, auth: Callable[..., dict[str, str]], role: str) -> None:
    expected = 200 if _holds(role, "system_monitoring:read") else 403
    assert client.get("/api/v1/system/health", headers=auth(role)).status_code == expected
    assert client.get("/api/v1/system/metrics/summary", headers=auth(role)).status_code == expected


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_simulator_access(
    client: Any, auth: Callable[..., dict[str, str]], database: dict[str, str], role: str
) -> None:
    from tests.agent_support import owner_exec

    owner_exec(database, "DELETE FROM simulator_runs")
    try:
        r = client.get("/api/v1/simulator/scenarios", headers=auth(role))
        assert r.status_code == (200 if _holds(role, "simulator:read") else 403)
        r = client.post("/api/v1/simulator/runs", headers=auth(role), json={"scenario": "healthy", "duration_s": 60})
        assert r.status_code == (201 if _holds(role, "simulator:execute") else 403), r.text
    finally:
        owner_exec(database, "DELETE FROM simulator_runs")


@pytest.mark.db
@pytest.mark.parametrize("role", TENANT_ROLES)
def test_technician_update_access(client: Any, auth: Callable[..., dict[str, str]], role: str) -> None:
    tech = client.get("/api/v1/technicians", headers=auth("maintenance_manager")).json()[0]
    r = client.patch(f"/api/v1/technicians/{tech['id']}", headers=auth(role), json={"available": tech["available"]})
    if _holds(role, "technician:update"):
        assert r.status_code == 200, r.text
    elif _holds(role, "technician:read") and role != "maintenance_technician":
        assert r.status_code == 403, r.text
    else:  # cannot read it, or it lies outside a line-scoped user's scope: indistinguishable from absent
        assert r.status_code in (403, 404), r.text
