"""Loads and validates ``permissions.yaml``: the role → permission catalog."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from functools import lru_cache
from importlib import resources
from typing import Any

import yaml

LETTER_TO_ACTION = {
    "R": "read",
    "C": "create",
    "U": "update",
    "D": "delete",
    "A": "approve",
    "X": "execute",
}


class ScopeType(StrEnum):
    PLATFORM = "PLATFORM"
    ORG = "ORG"
    FACTORY = "FACTORY"
    DEPARTMENT = "DEPARTMENT"
    LINE = "LINE"


@dataclass(frozen=True)
class RoleDef:
    key: str
    name: str
    scopes: frozenset[ScopeType]
    permissions: frozenset[str]
    platform_only: bool = False
    field_restrictions: dict[str, frozenset[str]] = field(default_factory=dict)


@dataclass(frozen=True)
class Catalog:
    resources: dict[str, frozenset[str]]  # resource -> allowed actions
    roles: dict[str, RoleDef]

    @property
    def permission_keys(self) -> list[str]:
        return sorted(f"{r}:{a}" for r, actions in self.resources.items() for a in actions)

    def role(self, key: str) -> RoleDef:
        return self.roles[key]


def _letters_to_actions(letters: str, where: str) -> frozenset[str]:
    unknown = set(letters) - LETTER_TO_ACTION.keys()
    if unknown:
        raise ValueError(f"{where}: unknown grant letters {sorted(unknown)}")
    return frozenset(LETTER_TO_ACTION[c] for c in letters)


def parse_catalog(raw: dict[str, Any]) -> Catalog:
    res = {name: _letters_to_actions(str(letters), f"resource {name}") for name, letters in raw["resources"].items()}
    roles: dict[str, RoleDef] = {}
    for key, spec in raw["roles"].items():
        perms: set[str] = set()
        for resource, letters in spec.get("grants", {}).items():
            if resource not in res:
                raise ValueError(f"role {key}: unknown resource {resource}")
            actions = _letters_to_actions(str(letters), f"role {key}/{resource}")
            if not actions <= res[resource]:
                raise ValueError(f"role {key}/{resource}: actions {sorted(actions - res[resource])} not defined")
            perms |= {f"{resource}:{a}" for a in actions}
        restrictions = {p: frozenset(fields) for p, fields in (spec.get("field_restrictions") or {}).items()}
        for p in restrictions:
            if p not in perms:
                raise ValueError(f"role {key}: field restriction on ungranted permission {p}")
        roles[key] = RoleDef(
            key=key,
            name=spec["name"],
            scopes=frozenset(ScopeType(s) for s in spec["scopes"]),
            permissions=frozenset(perms),
            platform_only=bool(spec.get("platform_only", False)),
            field_restrictions=restrictions,
        )
    return Catalog(resources=res, roles=roles)


@lru_cache
def get_catalog() -> Catalog:
    text = resources.files("factorypulse.authz").joinpath("permissions.yaml").read_text()
    return parse_catalog(yaml.safe_load(text))
