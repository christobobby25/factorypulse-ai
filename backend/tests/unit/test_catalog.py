"""Invariants of the role catalog that must hold regardless of how the matrix evolves."""

import pytest
import yaml

from factorypulse.authz.catalog import ScopeType, get_catalog, parse_catalog

CAT = get_catalog()


def test_catalog_loads_all_roles() -> None:
    assert len(CAT.roles) == 12  # 11 human roles (doc 03 §3) + the erp_integration service role
    assert set(CAT.roles) >= {"platform_admin", "org_admin", "auditor", "maintenance_technician"}


def test_only_platform_admin_creates_organizations() -> None:
    assert [r.key for r in CAT.roles.values() if "organization:create" in r.permissions] == ["platform_admin"]


def test_only_admins_manage_role_assignments() -> None:
    holders = {r.key for r in CAT.roles.values() if "role_assignment:create" in r.permissions}
    assert holders == {"platform_admin", "org_admin"}


def test_auditor_and_executive_are_read_only() -> None:
    for key in ("auditor", "executive"):
        writes = {p for p in CAT.roles[key].permissions if not p.endswith((":read", ":execute"))}
        assert writes == set(), key
    assert not any(p.endswith(":execute") for p in CAT.roles["auditor"].permissions)


def test_platform_admin_has_no_tenant_business_data() -> None:
    business = {
        "asset",
        "telemetry",
        "production_order",
        "maintenance_work_order",
        "purchase_order",
        "defect",
    }
    assert not {p.split(":")[0] for p in CAT.roles["platform_admin"].permissions} & business


def test_platform_admin_is_platform_only() -> None:
    assert CAT.roles["platform_admin"].platform_only
    assert CAT.roles["platform_admin"].scopes == {ScopeType.PLATFORM}
    assert all(not r.platform_only for k, r in CAT.roles.items() if k != "platform_admin")


def test_every_resource_has_a_reader() -> None:
    readers = {p.split(":")[0] for r in CAT.roles.values() for p in r.permissions if p.endswith(":read")}
    assert readers == set(CAT.resources)


@pytest.mark.parametrize(
    ("snippet", "message"),
    [
        (
            {"resources": {"x": "R"}, "roles": {"a": {"name": "A", "scopes": ["ORG"], "grants": {"y": "R"}}}},
            "unknown resource",
        ),
        (
            {
                "resources": {"x": "R"},
                "roles": {"a": {"name": "A", "scopes": ["ORG"], "grants": {"x": "RC"}}},
            },
            "not defined",
        ),
        ({"resources": {"x": "RQ"}, "roles": {}}, "unknown grant letters"),
    ],
)
def test_parser_rejects_invalid_catalogs(snippet: dict, message: str) -> None:  # type: ignore[type-arg]
    with pytest.raises(ValueError, match=message):
        parse_catalog(yaml.safe_load(yaml.safe_dump(snippet)))
