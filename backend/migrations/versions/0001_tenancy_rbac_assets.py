"""Tenancy, identity, RBAC, asset hierarchy, audit log, RLS.

Revision ID: 0001
Revises:
Create Date: 2026-12-09
"""

from alembic import op

from factorypulse.authz.sync import sync_catalog

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

# Tables carrying organization_id that get the standard tenant_isolation policy.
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
]

ORG_PATH_CHECK = "CHECK (subpath(scope_path, 0, 1) = text2ltree('o_' || replace(organization_id::text, '-', '')))"

AUDIT_COLS = """
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now(),
    created_by  uuid,
    updated_by  uuid,
    version     integer NOT NULL DEFAULT 1
"""


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS ltree")
    op.execute("CREATE EXTENSION IF NOT EXISTS pgcrypto")

    # Runtime group role. Login roles (local: fp_app_login; Azure: managed-identity principals) are granted
    # membership outside migrations. NOBYPASSRLS is the default, stated for clarity.
    op.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fp_app') THEN
            CREATE ROLE fp_app NOLOGIN NOBYPASSRLS;
          END IF;
        END $$;
    """)

    # Tenant context accessors used by every policy. Empty or unset -> NULL -> no rows (fail closed).
    op.execute("""
        CREATE FUNCTION app_current_org() RETURNS uuid LANGUAGE sql STABLE AS
          $$ SELECT nullif(current_setting('app.org_id', true), '')::uuid $$;
        CREATE FUNCTION app_is_platform_admin() RETURNS boolean LANGUAGE sql STABLE AS
          $$ SELECT coalesce(current_setting('app.is_platform_admin', true), '') = 'true' $$;
    """)

    # ------------------------------------------------------------------ tenancy & identity
    op.execute(f"""
        CREATE TABLE organizations (
            id                   uuid PRIMARY KEY,
            slug                 varchar(63) NOT NULL UNIQUE CHECK (slug ~ '^[a-z0-9][a-z0-9-]*$'),
            name                 varchar(200) NOT NULL,
            status               varchar(20) NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','SUSPENDED')),
            is_platform_operator boolean NOT NULL DEFAULT false,
            settings             jsonb NOT NULL DEFAULT '{{}}',
            scope_path           ltree NOT NULL,
            {AUDIT_COLS},
            CHECK (scope_path = text2ltree('o_' || replace(id::text, '-', '')))
        );
        CREATE UNIQUE INDEX one_platform_operator ON organizations (is_platform_operator) WHERE is_platform_operator;

        CREATE TABLE users (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL REFERENCES organizations(id),
            entra_object_id   uuid NOT NULL UNIQUE,
            email             varchar(320) NOT NULL,
            display_name      varchar(200) NOT NULL,
            status            varchar(20) NOT NULL DEFAULT 'ACTIVE' CHECK (status IN ('ACTIVE','DISABLED')),
            is_platform_admin boolean NOT NULL DEFAULT false,
            {AUDIT_COLS},
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, email)
        );

        -- Identity lookup used before tenant context exists. No RLS, no grants to fp_app: reachable only
        -- through the SECURITY DEFINER function below, which returns the minimum needed to set context.
        CREATE TABLE user_identities (
            entra_object_id uuid PRIMARY KEY,
            user_id         uuid NOT NULL UNIQUE,
            organization_id uuid NOT NULL
        );

        CREATE TABLE roles (
            key           varchar(64) PRIMARY KEY,
            name          varchar(100) NOT NULL,
            platform_only boolean NOT NULL DEFAULT false,
            scope_types   jsonb NOT NULL
        );
        CREATE TABLE permissions (
            key      varchar(100) PRIMARY KEY,
            resource varchar(64) NOT NULL,
            action   varchar(16) NOT NULL CHECK (action IN ('read','create','update','delete','approve','execute'))
        );
        CREATE TABLE role_permissions (
            role_key       varchar(64) NOT NULL REFERENCES roles(key) ON DELETE CASCADE,
            permission_key varchar(100) NOT NULL REFERENCES permissions(key) ON DELETE CASCADE,
            PRIMARY KEY (role_key, permission_key)
        );

        CREATE TABLE role_assignments (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            user_id         uuid NOT NULL,
            role_key        varchar(64) NOT NULL REFERENCES roles(key),
            scope_type      varchar(16) NOT NULL CHECK (scope_type IN ('ORG','FACTORY','DEPARTMENT','LINE')),
            scope_id        uuid NOT NULL,
            scope_path      ltree NOT NULL,
            expires_at      timestamptz,
            created_at      timestamptz NOT NULL DEFAULT now(),
            created_by      uuid,
            FOREIGN KEY (organization_id, user_id) REFERENCES users (organization_id, id) ON DELETE CASCADE,
            UNIQUE (user_id, role_key, scope_path),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON role_assignments (organization_id, user_id);
        CREATE INDEX ON role_assignments USING gist (scope_path);
    """)

    # ------------------------------------------------------------------ asset hierarchy
    op.execute(f"""
        CREATE TABLE factories (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL REFERENCES organizations(id),
            code            varchar(32) NOT NULL,
            name            varchar(200) NOT NULL,
            country         char(2) NOT NULL,
            timezone        varchar(64) NOT NULL,
            notes           text,
            scope_path      ltree NOT NULL,
            archived_at     timestamptz,
            {AUDIT_COLS},
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, code),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE departments (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            factory_id      uuid NOT NULL,
            code            varchar(32) NOT NULL,
            name            varchar(200) NOT NULL,
            notes           text,
            scope_path      ltree NOT NULL,
            archived_at     timestamptz,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, factory_id) REFERENCES factories (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, factory_id, code),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE production_lines (
            id                    uuid PRIMARY KEY,
            organization_id       uuid NOT NULL,
            department_id         uuid NOT NULL,
            code                  varchar(32) NOT NULL,
            name                  varchar(200) NOT NULL,
            product_family        varchar(100),
            target_units_per_hour integer NOT NULL CHECK (target_units_per_hour > 0),
            notes                 text,
            scope_path            ltree NOT NULL,
            archived_at           timestamptz,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, department_id) REFERENCES departments (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, department_id, code),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE machine_models (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL REFERENCES organizations(id),
            manufacturer      varchar(100) NOT NULL,
            model             varchar(100) NOT NULL,
            machine_type      varchar(32) NOT NULL CHECK (machine_type IN
                                ('CNC','PRESS','INJECTION_MOLDER','CONVEYOR','ROBOT','OVEN','PACKAGER')),
            operating_profile jsonb NOT NULL DEFAULT '{{}}',
            scope_path        ltree NOT NULL,
            {AUDIT_COLS},
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, manufacturer, model),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE machines (
            id               uuid PRIMARY KEY,
            organization_id  uuid NOT NULL,
            line_id          uuid NOT NULL,
            machine_model_id uuid NOT NULL,
            asset_tag        varchar(64) NOT NULL,
            name             varchar(200) NOT NULL,
            line_position    integer NOT NULL CHECK (line_position > 0),
            installed_on     date,
            criticality      char(1) NOT NULL DEFAULT 'B' CHECK (criticality IN ('A','B','C')),
            notes            text,
            scope_path       ltree NOT NULL,
            archived_at      timestamptz,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            FOREIGN KEY (organization_id, machine_model_id) REFERENCES machine_models (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, asset_tag),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE sensors (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            machine_id      uuid NOT NULL,
            sensor_type     varchar(16) NOT NULL CHECK (sensor_type IN
                              ('TEMPERATURE','VIBRATION','PRESSURE','RPM','POWER')),
            ordinal         integer NOT NULL DEFAULT 1 CHECK (ordinal > 0),
            unit            varchar(16) NOT NULL,
            sample_hz       numeric(8,3) NOT NULL CHECK (sample_hz > 0),
            notes           text,
            scope_path      ltree NOT NULL,
            archived_at     timestamptz,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (machine_id, sensor_type, ordinal),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE equipment_relationships (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL,
            source_machine_id uuid NOT NULL,
            target_machine_id uuid NOT NULL,
            relation          varchar(32) NOT NULL CHECK (relation IN ('FEEDS','DEPENDS_ON','SHARES_UTILITY')),
            created_at        timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (organization_id, source_machine_id) REFERENCES machines (organization_id, id),
            FOREIGN KEY (organization_id, target_machine_id) REFERENCES machines (organization_id, id),
            UNIQUE (source_machine_id, target_machine_id, relation),
            CHECK (source_machine_id <> target_machine_id)
        );

        CREATE INDEX ON factories USING gist (scope_path);
        CREATE INDEX ON departments USING gist (scope_path);
        CREATE INDEX ON departments (organization_id, factory_id);
        CREATE INDEX ON production_lines USING gist (scope_path);
        CREATE INDEX ON production_lines (organization_id, department_id);
        CREATE INDEX ON machines USING gist (scope_path);
        CREATE INDEX ON machines (organization_id, line_id);
        CREATE INDEX ON sensors USING gist (scope_path);
        CREATE INDEX ON sensors (organization_id, machine_id);
    """)

    # ------------------------------------------------------------------ audit log (append-only, hash-chained)
    op.execute("""
        CREATE TABLE audit_events (
            id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            organization_id uuid NOT NULL REFERENCES organizations(id),
            occurred_at     timestamptz NOT NULL DEFAULT now(),
            actor_type      varchar(20) NOT NULL CHECK (actor_type IN ('USER','AGENT','SYSTEM','PLATFORM_ADMIN')),
            actor_id        uuid,
            action          varchar(100) NOT NULL,
            resource_type   varchar(64) NOT NULL,
            resource_id     uuid,
            outcome         varchar(16) NOT NULL CHECK (outcome IN ('SUCCESS','DENIED','ERROR')),
            details         jsonb NOT NULL DEFAULT '{}',
            request_id      varchar(64),
            trace_id        varchar(32),
            prev_hash       bytea,
            hash            bytea NOT NULL
        );
        CREATE INDEX ON audit_events (organization_id, occurred_at DESC);
        CREATE INDEX ON audit_events (organization_id, resource_type, resource_id);

        CREATE FUNCTION audit_canonical(e audit_events) RETURNS text LANGUAGE sql IMMUTABLE AS $$
          SELECT concat_ws('|', e.organization_id::text,
                 to_char(e.occurred_at AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US'),
                 e.actor_type, coalesce(e.actor_id::text, ''), e.action, e.resource_type,
                 coalesce(e.resource_id::text, ''), e.outcome, e.details::text)
        $$;

        -- Chains each event to the previous event of the same organization. The advisory lock serializes
        -- concurrent appends per org so the chain stays linear.
        CREATE FUNCTION audit_chain() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          PERFORM pg_advisory_xact_lock(hashtextextended(NEW.organization_id::text, 0));
          SELECT hash INTO NEW.prev_hash FROM audit_events
            WHERE organization_id = NEW.organization_id ORDER BY id DESC LIMIT 1;
          NEW.hash := digest(coalesce(encode(NEW.prev_hash, 'hex'), '') || '|' || audit_canonical(NEW), 'sha256');
          RETURN NEW;
        END $$;
        CREATE TRIGGER audit_chain BEFORE INSERT ON audit_events FOR EACH ROW EXECUTE FUNCTION audit_chain();

        -- Returns the id of the first event whose hash does not verify (NULL = chain intact).
        CREATE FUNCTION audit_verify_chain(org uuid) RETURNS bigint LANGUAGE plpgsql STABLE AS $$
        DECLARE e audit_events; prev bytea := NULL;
        BEGIN
          FOR e IN SELECT * FROM audit_events WHERE organization_id = org ORDER BY id LOOP
            IF e.prev_hash IS DISTINCT FROM prev
               OR e.hash <> digest(coalesce(encode(prev, 'hex'), '') || '|' || audit_canonical(e), 'sha256') THEN
              RETURN e.id;
            END IF;
            prev := e.hash;
          END LOOP;
          RETURN NULL;
        END $$;
    """)

    # ------------------------------------------------------------------ integrity triggers
    op.execute("""
        -- Keep user_identities in sync with users (runs as owner: fp_app has no access to user_identities).
        CREATE FUNCTION sync_user_identity() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = public, pg_temp AS $$
        BEGIN
          IF TG_OP = 'DELETE' THEN
            DELETE FROM user_identities WHERE user_id = OLD.id; RETURN OLD;
          END IF;
          INSERT INTO user_identities (entra_object_id, user_id, organization_id)
            VALUES (NEW.entra_object_id, NEW.id, NEW.organization_id)
          ON CONFLICT (user_id) DO UPDATE
            SET entra_object_id = EXCLUDED.entra_object_id, organization_id = EXCLUDED.organization_id;
          RETURN NEW;
        END $$;
        CREATE TRIGGER sync_user_identity AFTER INSERT OR UPDATE OF entra_object_id, organization_id OR DELETE
          ON users FOR EACH ROW EXECUTE FUNCTION sync_user_identity();

        -- Resolves a token's object id to (user, org) so the API can set tenant context. Minimal disclosure.
        CREATE FUNCTION auth_resolve_identity(oid uuid)
          RETURNS TABLE (user_id uuid, organization_id uuid)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT user_id, organization_id FROM user_identities WHERE entra_object_id = oid
        $$;
        REVOKE ALL ON FUNCTION auth_resolve_identity(uuid) FROM PUBLIC;

        -- Platform admins may exist only in the platform operator organization.
        CREATE FUNCTION guard_platform_admin() RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER
        SET search_path = public, pg_temp AS $$
        BEGIN
          IF NEW.is_platform_admin AND NOT EXISTS (
               SELECT 1 FROM organizations WHERE id = NEW.organization_id AND is_platform_operator) THEN
            RAISE EXCEPTION 'platform admin must belong to the platform operator organization'
              USING ERRCODE = 'check_violation';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER guard_platform_admin BEFORE INSERT OR UPDATE OF is_platform_admin, organization_id
          ON users FOR EACH ROW EXECUTE FUNCTION guard_platform_admin();

        -- Role assignments: platform-only roles are never assignable; scope type must suit the role.
        CREATE FUNCTION guard_role_assignment() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE r roles;
        BEGIN
          SELECT * INTO r FROM roles WHERE key = NEW.role_key;
          IF r.platform_only THEN
            RAISE EXCEPTION 'role % cannot be assigned', NEW.role_key USING ERRCODE = 'check_violation';
          END IF;
          IF NOT (r.scope_types ? NEW.scope_type) THEN
            RAISE EXCEPTION 'role % cannot be scoped to %', NEW.role_key, NEW.scope_type
              USING ERRCODE = 'check_violation';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER guard_role_assignment BEFORE INSERT OR UPDATE ON role_assignments
          FOR EACH ROW EXECUTE FUNCTION guard_role_assignment();
    """)

    # ------------------------------------------------------------------ row-level security
    for table in TENANT_TABLES:
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant_isolation ON {table}
              USING (organization_id = app_current_org())
              WITH CHECK (organization_id = app_current_org());
        """)
    op.execute("""
        ALTER TABLE organizations ENABLE ROW LEVEL SECURITY;
        ALTER TABLE organizations FORCE ROW LEVEL SECURITY;
        -- Members see their own organization; platform admins see organization metadata (not business data).
        CREATE POLICY tenant_isolation ON organizations
          USING (id = app_current_org() OR app_is_platform_admin())
          WITH CHECK (id = app_current_org() OR app_is_platform_admin());
    """)

    # ------------------------------------------------------------------ grants
    tenant_rw = ", ".join(t for t in TENANT_TABLES if t != "audit_events")
    op.execute(f"""
        GRANT USAGE ON SCHEMA public TO fp_app;
        GRANT SELECT, INSERT ON organizations TO fp_app;
        GRANT UPDATE (name, settings, updated_at, updated_by, version) ON organizations TO fp_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON {tenant_rw} TO fp_app;
        REVOKE UPDATE ON users FROM fp_app;
        GRANT UPDATE (email, display_name, status, updated_at, updated_by, version) ON users TO fp_app;
        GRANT SELECT ON roles, permissions, role_permissions TO fp_app;
        GRANT SELECT, INSERT ON audit_events TO fp_app;   -- append-only for the application
        GRANT EXECUTE ON FUNCTION auth_resolve_identity(uuid), audit_verify_chain(uuid) TO fp_app;
    """)

    sync_catalog(op.get_bind())


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION IF EXISTS audit_chain(), audit_verify_chain(uuid), sync_user_identity(),
            auth_resolve_identity(uuid), guard_platform_admin(), guard_role_assignment() CASCADE;
        DROP TABLE IF EXISTS audit_events, equipment_relationships, sensors, machines, machine_models,
            production_lines, departments, factories, role_assignments, role_permissions, permissions, roles,
            user_identities, users, organizations CASCADE;
        DROP FUNCTION IF EXISTS app_current_org(), app_is_platform_admin() CASCADE;
    """)
    # audit_canonical(audit_events) is dropped with its table. The fp_app role and extensions are
    # cluster/database-level and intentionally left in place.
