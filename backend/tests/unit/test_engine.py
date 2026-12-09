import uuid

import pytest

from factorypulse.authz.engine import ROOT, Assignment, Principal, child_path, covers, org_path

ORG = uuid.UUID(int=1)
F1, F2, D1, L1 = (uuid.UUID(int=i) for i in (2, 3, 4, 5))
OP = org_path(ORG)
F1P = child_path(OP, "f", F1)
F2P = child_path(OP, "f", F2)
D1P = child_path(F1P, "d", D1)
L1P = child_path(D1P, "l", L1)


def p(*assignments: tuple[str, str], platform: bool = False) -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        org_id=ORG,
        is_platform_admin=platform,
        assignments=tuple(Assignment(r, s) for r, s in assignments),
    )


@pytest.mark.parametrize(
    ("scope", "target", "expected"),
    [
        (OP, F1P, True),
        (F1P, F1P, True),
        (F1P, L1P, True),
        (F1P, F2P, False),
        (L1P, F1P, False),
        (ROOT, F1P, True),
        (F1P, F1P + "0", False),
    ],  # label-prefix collision must not match
)
def test_covers(scope: str, target: str, expected: bool) -> None:
    assert covers(scope, target) is expected


def test_factory_scoped_role_is_confined_to_factory() -> None:
    pm = p(("plant_manager", F1P))
    assert pm.has("asset:create", L1P)
    assert not pm.has("asset:create", F2P)
    assert not pm.has("asset:create", OP)  # cannot create a new factory at org level
    assert pm.allowed_paths("asset:read") == [F1P]


def test_can_see_includes_ancestors_only_for_reads() -> None:
    tech = p(("maintenance_technician", L1P))
    assert tech.can_see("asset:read", F1P)  # ancestor of their line
    assert tech.can_see("asset:read", OP)
    assert not tech.can_see("asset:read", F2P)  # sibling factory
    assert not tech.has("asset:read", F1P)


def test_permissions_union_across_assignments() -> None:
    both = p(("production_manager", L1P), ("quality_manager", F2P))
    assert both.has("production_order:create", L1P)
    assert both.has("quality_inspection:delete", F2P)
    assert not both.has("quality_inspection:delete", L1P)
    assert both.allowed_paths("asset:read") == sorted([L1P, F2P])


def test_platform_admin_root_scope_and_no_business_permissions() -> None:
    admin = p(platform=True)
    assert admin.has("organization:create", ROOT)
    assert admin.allowed_paths("organization:read") is None
    assert not admin.has_anywhere("asset:read")


def test_field_restrictions() -> None:
    mm = p(("maintenance_manager", F1P))
    assert mm.field_restriction("asset:update", L1P) == {"criticality", "notes"}
    combined = p(("maintenance_manager", F1P), ("plant_manager", F1P))
    assert combined.field_restriction("asset:update", L1P) is None  # unrestricted grant wins


def test_unknown_role_grants_nothing() -> None:
    assert p(("ghost_role", OP)).permission_keys == []
