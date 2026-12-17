"""PostgreSQL row-level security, exercised directly as the runtime role (bypassing all application code)."""

from typing import Any

import psycopg
import pytest

from tests.conftest import set_ctx

pytestmark = pytest.mark.db

TENANT_TABLES = [
    "users",
    "role_assignments",
    "factories",
    "departments",
    "production_lines",
    "machine_models",
    "machines",
    "sensors",
    "equipment_relationships",
    "audit_events",
    "machine_state",
    "machine_anomalies",
    "incidents",
    "ts_readings",
    "ts_minute",
    "ts_ingest_minute",
    "technicians",
    "approval_requests",
    "approval_decisions",
    "maintenance_work_orders",
    "machine_shutdowns",
    "agent_principals",
    "agent_runs",
    "agent_steps",
    "api_idempotency",
    "org_counters",
    # M5 operations domains
    "suppliers",
    "inventory_items",
    "material_lots",
    "purchase_orders",
    "purchase_order_lines",
    "inventory_movements",
    "production_orders",
    "production_batches",
    "batch_material_lots",
    "production_metrics",
    "quality_inspections",
    "defects",
    "integration_events",
    "knowledge_documents",
    # M8 administration
    "simulator_runs",
    # M9 hardening
    "notifications",
    "break_glass_sessions",
]
# Tables with organization_id that intentionally have no tenant RLS, with the reason.
RLS_EXEMPT = {
    "user_identities": "no fp_app grants; reachable only via SECURITY DEFINER auth_resolve_identity()",
    "bus_messages": "worker-only queue: fp_app may only INSERT (outbox); consumers adopt each message's tenant",
}


def org_ids(owner_conn: psycopg.Connection[Any]) -> tuple[str, str]:
    rows = owner_conn.execute(
        "SELECT id::text FROM organizations WHERE slug IN ('acme-precision','borealis-components') ORDER BY slug"
    ).fetchall()
    return rows[0][0], rows[1][0]


def test_every_tenant_table_forces_rls(owner_conn: psycopg.Connection[Any]) -> None:
    """Fails as soon as a migration adds an organization_id table without FORCE RLS + tenant_isolation policy."""
    rows = owner_conn.execute("""
        SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity,
               EXISTS (SELECT 1 FROM pg_policy p WHERE p.polrelid = c.oid AND p.polname = 'tenant_isolation')
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE n.nspname = 'public' AND c.relkind = 'r'
          AND EXISTS (SELECT 1 FROM information_schema.columns
                      WHERE table_schema = 'public' AND table_name = c.relname AND column_name = 'organization_id')
    """).fetchall()
    assert rows, "no tenant tables found"
    offenders = [
        name for name, enabled, forced, policy in rows if name not in RLS_EXEMPT and not (enabled and forced and policy)
    ]
    assert offenders == []


@pytest.mark.parametrize("table", [*TENANT_TABLES, "organizations"])
def test_no_context_sees_nothing(app_conn: psycopg.Connection[Any], table: str) -> None:
    assert app_conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


@pytest.mark.parametrize("table", TENANT_TABLES)
def test_context_sees_only_own_tenant(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any], table: str
) -> None:
    acme, borealis = org_ids(owner_conn)
    set_ctx(app_conn, borealis)
    orgs = {r[0] for r in app_conn.execute(f"SELECT DISTINCT organization_id::text FROM {table}")}
    assert orgs <= {borealis}
    assert acme not in orgs


def test_insert_into_other_tenant_rejected(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    acme, borealis = org_ids(owner_conn)
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.InsufficientPrivilege, match="row-level security"):
        app_conn.execute(
            "INSERT INTO factories (id, organization_id, code, name, country, timezone, scope_path) "
            "VALUES (gen_random_uuid(), %s, 'X1', 'Sneaky', 'US', 'UTC', text2ltree('o_' || replace(%s, '-', '')))",
            (acme, acme),
        )


def test_update_cannot_move_row_to_other_tenant(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    acme, borealis = org_ids(owner_conn)
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute("UPDATE machine_models SET organization_id = %s", (acme,))


def test_composite_fk_blocks_cross_tenant_parent(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    """Even with correct tenant context, a child cannot reference another tenant's parent."""
    acme, borealis = org_ids(owner_conn)
    acme_factory = owner_conn.execute("SELECT id FROM factories WHERE organization_id = %s LIMIT 1", (acme,)).fetchone()
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        app_conn.execute(
            "INSERT INTO departments (id, organization_id, factory_id, code, name, scope_path) VALUES "
            "(gen_random_uuid(), %s, %s, 'X', 'X', text2ltree('o_' || replace(%s, '-', '')))",
            (borealis, acme_factory[0], borealis),  # type: ignore[index]
        )


def test_scope_path_must_be_inside_own_org(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    acme, borealis = org_ids(owner_conn)
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.CheckViolation):
        app_conn.execute(
            "INSERT INTO factories (id, organization_id, code, name, country, timezone, scope_path) "
            "VALUES (gen_random_uuid(), %s, 'X2', 'X', 'US', 'UTC', text2ltree('o_' || replace(%s, '-', '')))",
            (borealis, acme),
        )


def test_audit_log_is_append_only(app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]) -> None:
    _, borealis = org_ids(owner_conn)
    set_ctx(app_conn, borealis)
    for stmt in ("UPDATE audit_events SET outcome = 'SUCCESS'", "DELETE FROM audit_events"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app_conn.execute(stmt)
        app_conn.rollback()
        set_ctx(app_conn, borealis)


def test_identity_table_not_readable_by_app(app_conn: psycopg.Connection[Any]) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        app_conn.execute("SELECT * FROM user_identities")


def test_auth_resolver_returns_only_the_requested_identity(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    oid = owner_conn.execute("SELECT entra_object_id FROM users LIMIT 1").fetchone()[0]  # type: ignore[index]
    rows = app_conn.execute("SELECT * FROM auth_resolve_identity(%s)", (oid,)).fetchall()
    assert len(rows) == 1 and len(rows[0]) == 2  # (user_id, organization_id) only


def test_platform_admin_flag_cannot_be_set_by_app(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    _, borealis = org_ids(owner_conn)
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.InsufficientPrivilege):  # column-level UPDATE grant excludes the flag
        app_conn.execute("UPDATE users SET is_platform_admin = true")
    app_conn.rollback()
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.CheckViolation, match="platform operator"):
        app_conn.execute(
            "INSERT INTO users (id, organization_id, entra_object_id, email, display_name, is_platform_admin) "
            "VALUES (gen_random_uuid(), %s, gen_random_uuid(), 'x@y.example', 'X', true)",
            (borealis,),
        )


def test_platform_only_role_cannot_be_assigned_in_db(
    app_conn: psycopg.Connection[Any], owner_conn: psycopg.Connection[Any]
) -> None:
    _, borealis = org_ids(owner_conn)
    user_id = owner_conn.execute("SELECT id FROM users WHERE organization_id = %s LIMIT 1", (borealis,)).fetchone()[0]  # type: ignore[index]
    set_ctx(app_conn, borealis)
    with pytest.raises(psycopg.errors.CheckViolation, match="cannot be assigned"):
        app_conn.execute(
            "INSERT INTO role_assignments (id, organization_id, user_id, role_key, scope_type, scope_id, scope_path) "
            "VALUES (gen_random_uuid(), %s, %s, 'platform_admin', 'ORG', %s, text2ltree('o_' || replace(%s, '-', '')))",
            (borealis, user_id, borealis, borealis),
        )
