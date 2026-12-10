"""``fp-db``: database migrations (run by the migrate job in Azure, and usable locally).

    fp-db upgrade          # alembic upgrade head, as the schema owner (FP_DATABASE_OWNER_URL)
    fp-db upgrade-azure    # upgrade, then map Entra workload identities to application roles (FP_DB_PRINCIPALS)

``FP_DB_PRINCIPALS`` is JSON, ``{"fp_app": ["id-fp-dev-swc-api"], "fp_worker": ["id-fp-dev-swc-stream", ...]}``;
Terraform writes it (infra/modules/platform/apps.tf). On Azure Database for PostgreSQL each managed identity
becomes a login role through ``pgaadauth_create_principal`` (in the ``postgres`` database) and is granted exactly
one application role. RLS and every grant live on the application roles, so this step never widens access.
infra/scripts/entra-principals.sql is the manual equivalent.
"""

from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path

from sqlalchemy import Connection, text
from sqlalchemy.engine import make_url

from factorypulse.core.config import Settings, get_settings
from factorypulse.core.db import make_sync_engine

APP_ROLES = ("fp_app", "fp_worker")
# Azure resource names for user-assigned identities: letters, digits, hyphens and underscores, at most 128.
IDENTITY_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")


def alembic_ini() -> Path:
    """alembic.ini: FP_ALEMBIC_INI, the working directory (the container's /app), or the source checkout."""
    candidates = [os.environ.get("FP_ALEMBIC_INI"), "alembic.ini", Path(__file__).resolve().parents[2] / "alembic.ini"]
    for c in candidates:
        if c and Path(c).is_file():
            return Path(c)
    raise SystemExit("alembic.ini not found (set FP_ALEMBIC_INI)")


def upgrade(revision: str = "head") -> None:
    from alembic import command
    from alembic.config import Config

    command.upgrade(Config(str(alembic_ini())), revision)


def parse_principals(raw: str) -> dict[str, list[str]]:
    """Validate FP_DB_PRINCIPALS: known application roles only, identity names only (they become SQL identifiers)."""
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("FP_DB_PRINCIPALS must be a JSON object of role -> [identity names]")
    out: dict[str, list[str]] = {}
    seen: dict[str, str] = {}
    for role, names in data.items():
        if role not in APP_ROLES:
            raise ValueError(f"unknown application role {role!r} (allowed: {', '.join(APP_ROLES)})")
        if not isinstance(names, list) or not all(isinstance(n, str) for n in names):
            raise ValueError(f"{role}: expected a list of identity names")
        for n in names:
            if not IDENTITY_NAME.fullmatch(n):
                raise ValueError(f"invalid identity name {n!r}")
            if n in seen and seen[n] != role:
                raise ValueError(f"{n!r} is mapped to both {seen[n]} and {role}: one application role per identity")
            seen[n] = role
        out[role] = sorted(set(names))
    return out


def _quote(conn: Connection, name: str) -> str:
    return str(conn.dialect.identifier_preparer.quote(name))


def map_principals(settings: Settings, principals: dict[str, list[str]]) -> dict[str, list[str]]:
    """Create missing Entra principals and grant each its application role. Idempotent; returns what was created."""
    names = sorted({n for ns in principals.values() for n in ns})
    owner = make_url(settings.database_owner_url)
    created: list[str] = []
    admin = make_sync_engine(owner.set(database="postgres").render_as_string(hide_password=False), settings)
    try:
        with admin.begin() as conn:
            existing = set(
                conn.execute(text("SELECT rolname FROM pg_roles WHERE rolname = ANY(:n)"), {"n": names}).scalars()
            )
            for n in names:
                if n not in existing:
                    # Arguments: role name (= the identity's display name), is_admin, is_mfa.
                    conn.execute(text("SELECT * FROM pgaadauth_create_principal(:n, false, false)"), {"n": n})
                    created.append(n)
    finally:
        admin.dispose()
    app = make_sync_engine(settings.database_owner_url, settings)
    try:
        with app.begin() as conn:
            for role, members in principals.items():
                for n in members:
                    conn.execute(text(f"GRANT {role} TO {_quote(conn, n)}"))  # role is from APP_ROLES
    finally:
        app.dispose()
    return {"created": created, "granted": [f"{r}:{n}" for r, ns in principals.items() for n in ns]}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="fp-db", description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    up = sub.add_parser("upgrade", help="apply migrations")
    up.add_argument("revision", nargs="?", default="head")
    sub.add_parser("upgrade-azure", help="apply migrations, then map Entra identities to application roles")
    args = parser.parse_args(argv)
    if args.cmd == "upgrade":
        upgrade(args.revision)
        return 0
    settings = get_settings()
    principals = parse_principals(os.environ.get("FP_DB_PRINCIPALS", "{}"))
    upgrade()
    print(json.dumps(map_principals(settings, principals)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
