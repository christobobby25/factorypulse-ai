"""``fp-db upgrade-azure`` principal mapping. Azure's ``pgaadauth_create_principal`` is stubbed in the ``postgres``
database (it creates a plain login role), so the grant logic runs against a real server."""

from __future__ import annotations

from typing import Any

import psycopg
import pytest

from factorypulse.core.config import Settings
from factorypulse.db_cli import map_principals, parse_principals
from tests.agent_support import libpq

pytestmark = pytest.mark.db
NAMES = ["id-fp-test-api", "id-fp-test-stream", "id-fp-test-agent"]


@pytest.fixture
def admin(database: dict[str, str]) -> Any:
    url = libpq(database["owner"]).rsplit("/", 1)[0] + "/postgres"
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("""
            CREATE OR REPLACE FUNCTION pgaadauth_create_principal(n text, is_admin boolean, is_mfa boolean)
            RETURNS text LANGUAGE plpgsql AS $$ BEGIN EXECUTE format('CREATE ROLE %I LOGIN', n); RETURN n; END $$
        """)
        yield conn
        for n in NAMES:
            conn.execute(f'DROP ROLE IF EXISTS "{n}"')
        conn.execute("DROP FUNCTION IF EXISTS pgaadauth_create_principal(text, boolean, boolean)")


def _member_of(conn: Any, name: str) -> set[str]:
    rows = conn.execute(
        "SELECT g.rolname FROM pg_auth_members m JOIN pg_roles g ON g.oid = m.roleid "
        "JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = %s",
        (name,),
    ).fetchall()
    return {r[0] for r in rows}


def test_identities_become_logins_with_one_application_role(admin: Any, settings: Settings) -> None:
    principals = parse_principals(
        '{"fp_app": ["id-fp-test-api"], "fp_worker": ["id-fp-test-stream", "id-fp-test-agent"]}'
    )
    first = map_principals(settings, principals)
    assert sorted(first["created"]) == sorted(NAMES)
    assert _member_of(admin, "id-fp-test-api") == {"fp_app"}
    assert _member_of(admin, "id-fp-test-stream") == {"fp_worker"}
    # Idempotent: a second deploy creates nothing and grants are no-ops.
    assert map_principals(settings, principals)["created"] == []
    assert _member_of(admin, "id-fp-test-agent") == {"fp_worker"}


@pytest.mark.parametrize(
    "raw",
    [
        '{"fp_owner": ["x"]}',  # not an application role
        '{"fp_app": ["bad\\"; DROP TABLE users; --"]}',  # not an identity name
        '{"fp_app": ["a"], "fp_worker": ["a"]}',  # two roles for one identity
        '["fp_app"]',
    ],
)
def test_principals_are_validated(raw: str) -> None:
    with pytest.raises(ValueError, match=r"role|identity|object"):
        parse_principals(raw)
