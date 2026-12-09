"""Scoped RBAC decision engine (docs/architecture/03-rbac.md §1).

A principal may perform ``resource:action`` on a target when one of its assignments grants a role holding that
permission at a scope whose ``scope_path`` is an ancestor of (or equal to) the target's ``scope_path``.
Tenant isolation is enforced separately (and additionally) by PostgreSQL RLS.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from enum import StrEnum
from functools import cached_property

from factorypulse.authz.catalog import Catalog, get_catalog

ROOT = ""  # matches every path; only platform-level assignments use it


class ActorType(StrEnum):
    USER = "USER"
    AGENT = "AGENT"
    SYSTEM = "SYSTEM"
    PLATFORM_ADMIN = "PLATFORM_ADMIN"


def label(prefix: str, ident: uuid.UUID) -> str:
    return f"{prefix}_{ident.hex}"


def org_path(org_id: uuid.UUID) -> str:
    return label("o", org_id)


def child_path(parent_path: str, prefix: str, ident: uuid.UUID) -> str:
    return f"{parent_path}.{label(prefix, ident)}"


def covers(scope_path: str, target_path: str) -> bool:
    """True when ``scope_path`` is an ancestor of or equal to ``target_path`` (ltree ``target <@ scope``)."""
    return scope_path == ROOT or target_path == scope_path or target_path.startswith(scope_path + ".")


@dataclass(frozen=True)
class Assignment:
    role_key: str
    scope_path: str
    assignment_id: uuid.UUID | None = None


@dataclass(frozen=True)
class Principal:
    user_id: uuid.UUID
    org_id: uuid.UUID
    actor_type: ActorType = ActorType.USER
    is_platform_admin: bool = False
    assignments: tuple[Assignment, ...] = ()
    display_name: str = ""
    # Explicit (permission, scope_path, role_key | None) grants, used for agent principals, whose effective
    # permissions are computed per run (doc 03 §4). role_key carries field restrictions over from the user.
    direct_grants: tuple[tuple[str, str, str | None], ...] = ()
    catalog: Catalog = field(default_factory=get_catalog, compare=False, repr=False)

    @cached_property
    def _grants(self) -> dict[str, list[tuple[str, str | None]]]:
        """permission key -> [(scope_path, role_key)]"""
        out: dict[str, list[tuple[str, str | None]]] = {}
        for perm, scope, role_key in self.direct_grants:
            out.setdefault(perm, []).append((scope, role_key))
        effective = list(self.assignments)
        if self.is_platform_admin:
            effective.append(Assignment("platform_admin", ROOT))
        for a in effective:
            role = self.catalog.roles.get(a.role_key)
            if role is None:
                continue
            for perm in role.permissions:
                out.setdefault(perm, []).append((a.scope_path, a.role_key))
        return out

    @property
    def permission_keys(self) -> list[str]:
        return sorted(self._grants)

    def grants(self) -> list[tuple[str, str, str | None]]:
        """All (permission, scope_path, role_key) grants: the input for computing an agent's effective set."""
        return [(perm, scope, role) for perm, entries in self._grants.items() for scope, role in entries]

    @property
    def role_keys(self) -> set[str]:
        keys = {a.role_key for a in self.assignments}
        if self.is_platform_admin:
            keys.add("platform_admin")
        return keys

    def has(self, permission: str, target_path: str) -> bool:
        return any(covers(scope, target_path) for scope, _ in self._grants.get(permission, ()))

    def can_see(self, permission: str, target_path: str) -> bool:
        """Read rule for hierarchical metadata: the target is inside a granted scope, or is an *ancestor* of
        one (a line-scoped user can see the names of their line's department, factory and org)."""
        return any(
            covers(scope, target_path) or covers(target_path, scope) for scope, _ in self._grants.get(permission, ())
        )

    def roles_granting(self, permission: str, target_path: str) -> set[str | None]:
        """Role keys through which ``permission`` covers ``target_path`` (``None`` = a direct grant). Used for
        attribute conditions that depend on *why* access is granted (e.g. technicians: assigned work only)."""
        return {role for scope, role in self._grants.get(permission, ()) if covers(scope, target_path)}

    def has_anywhere(self, permission: str) -> bool:
        return permission in self._grants

    def allowed_paths(self, permission: str) -> list[str] | None:
        """Scope paths to filter queries by. ``None`` means unrestricted (within the tenant); ``[]`` means none."""
        scopes = [scope for scope, _ in self._grants.get(permission, ())]
        if ROOT in scopes:
            return None
        return sorted(set(scopes))

    def field_restriction(self, permission: str, target_path: str) -> frozenset[str] | None:
        """Fields an update may touch. ``None`` = unrestricted. Grants are unioned: any unrestricted grant wins."""
        allowed: set[str] = set()
        for scope, role_key in self._grants.get(permission, ()):
            if not covers(scope, target_path):
                continue
            if role_key is None:
                return None
            restriction = self.catalog.roles[role_key].field_restrictions.get(permission)
            if restriction is None:
                return None
            allowed |= restriction
        return frozenset(allowed)
