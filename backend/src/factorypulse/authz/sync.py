"""Synchronises the roles / permissions / role_permissions tables with ``permissions.yaml``.

Runs inside migrations (as the schema owner) and via ``fp-seed sync-catalog`` when the catalog changes.
"""

from __future__ import annotations

import json

from sqlalchemy import Connection, text

from factorypulse.authz.catalog import Catalog, get_catalog


def sync_catalog(conn: Connection, catalog: Catalog | None = None) -> None:
    catalog = catalog or get_catalog()
    for key in catalog.permission_keys:
        resource, action = key.split(":")
        conn.execute(
            text("INSERT INTO permissions (key, resource, action) VALUES (:k, :r, :a) ON CONFLICT (key) DO NOTHING"),
            {"k": key, "r": resource, "a": action},
        )
    for role in catalog.roles.values():
        conn.execute(
            text("""
                INSERT INTO roles (key, name, platform_only, scope_types)
                VALUES (:k, :n, :p, CAST(:s AS jsonb))
                ON CONFLICT (key) DO UPDATE
                  SET name = EXCLUDED.name, platform_only = EXCLUDED.platform_only, scope_types = EXCLUDED.scope_types
            """),
            {"k": role.key, "n": role.name, "p": role.platform_only, "s": json.dumps(sorted(role.scopes))},
        )
        conn.execute(text("DELETE FROM role_permissions WHERE role_key = :k"), {"k": role.key})
        for perm in sorted(role.permissions):
            conn.execute(
                text("INSERT INTO role_permissions (role_key, permission_key) VALUES (:r, :p)"),
                {"r": role.key, "p": perm},
            )
    conn.execute(text("DELETE FROM permissions WHERE NOT (key = ANY(:keys))"), {"keys": catalog.permission_keys})
