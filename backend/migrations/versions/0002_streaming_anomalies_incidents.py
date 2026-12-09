"""Streaming: machine state, anomalies, incidents, Postgres event bus, local time-series store.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-09
"""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

TENANT_TABLES = ["machine_state", "machine_anomalies", "incidents", "ts_readings", "ts_minute"]
ORG_PATH_CHECK = "CHECK (subpath(scope_path, 0, 1) = text2ltree('o_' || replace(organization_id::text, '-', '')))"


def upgrade() -> None:
    # Worker role: background consumers (stream processor, ts sink, correlator). Member of fp_app, so tenant
    # data stays under RLS; additionally owns the bus tables, which the API may only append to.
    op.execute("""
        DO $$ BEGIN
          IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'fp_worker') THEN
            CREATE ROLE fp_worker NOLOGIN NOBYPASSRLS;
          END IF;
        END $$;
        GRANT fp_app TO fp_worker;
    """)

    op.execute(f"""
        CREATE TABLE machine_state (
            machine_id       uuid PRIMARY KEY,
            organization_id  uuid NOT NULL,
            state            varchar(16) NOT NULL CHECK (state IN
                               ('RUNNING','IDLE','STOPPED','FAULT','MAINTENANCE','OFFLINE')),
            last_readings    jsonb NOT NULL DEFAULT '{{}}',
            health_score     numeric(5,1) NOT NULL DEFAULT 100 CHECK (health_score BETWEEN 0 AND 100),
            active_anomalies integer NOT NULL DEFAULT 0,
            operating_hours  numeric(12,3),
            production_count bigint,
            last_error_code  varchar(32),
            last_seq         bigint NOT NULL,
            observed_at      timestamptz NOT NULL,
            updated_at       timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id) ON DELETE CASCADE
        );

        CREATE TABLE incidents (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            factory_id      uuid NOT NULL,
            line_id         uuid,
            correlation_key varchar(200) NOT NULL,
            title           varchar(300) NOT NULL,
            status          varchar(16) NOT NULL DEFAULT 'OPEN'
                              CHECK (status IN ('OPEN','INVESTIGATING','MITIGATING','RESOLVED')),
            severity        varchar(10) NOT NULL CHECK (severity IN ('LOW','MEDIUM','HIGH','CRITICAL')),
            anomaly_types   text[] NOT NULL DEFAULT '{{}}',
            machine_ids     uuid[] NOT NULL DEFAULT '{{}}',
            anomaly_count   integer NOT NULL DEFAULT 0,
            opened_at       timestamptz NOT NULL,
            last_anomaly_at timestamptz NOT NULL,
            resolved_at     timestamptz,
            resolution_note text,
            last_agent_task_at timestamptz,
            scope_path      ltree NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now(),
            updated_at      timestamptz NOT NULL DEFAULT now(),
            updated_by      uuid,
            version         integer NOT NULL DEFAULT 1,
            FOREIGN KEY (organization_id, factory_id) REFERENCES factories (organization_id, id),
            FOREIGN KEY (organization_id, line_id) REFERENCES production_lines (organization_id, id),
            UNIQUE (organization_id, id),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON incidents (organization_id, status, severity, opened_at DESC);
        CREATE INDEX ON incidents (organization_id, correlation_key, last_anomaly_at DESC) WHERE status <> 'RESOLVED';
        CREATE INDEX ON incidents USING gist (scope_path);

        CREATE TABLE machine_anomalies (
            id               uuid PRIMARY KEY,
            organization_id  uuid NOT NULL,
            machine_id       uuid NOT NULL,
            line_id          uuid NOT NULL,
            factory_id       uuid NOT NULL,
            incident_id      uuid,
            detector         varchar(40) NOT NULL,
            anomaly_type     varchar(40) NOT NULL,
            severity         varchar(10) NOT NULL CHECK (severity IN ('LOW','MEDIUM','HIGH','CRITICAL')),
            sensor_type      varchar(16),
            window_start     timestamptz NOT NULL,
            window_end       timestamptz NOT NULL,
            evidence         jsonb NOT NULL DEFAULT '{{}}',
            dedup_key        varchar(300) NOT NULL,
            status           varchar(16) NOT NULL DEFAULT 'OPEN' CHECK (status IN ('OPEN','ACKNOWLEDGED')),
            acknowledged_by  uuid,
            acknowledged_at  timestamptz,
            detected_at      timestamptz NOT NULL DEFAULT now(),
            source_enqueued_at timestamptz,
            scope_path       ltree NOT NULL,
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id),
            FOREIGN KEY (organization_id, incident_id) REFERENCES incidents (organization_id, id),
            UNIQUE (organization_id, dedup_key),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON machine_anomalies (organization_id, machine_id, window_start DESC);
        CREATE INDEX ON machine_anomalies (organization_id, incident_id);
        CREATE INDEX ON machine_anomalies USING gist (scope_path);

        -- Local time-series store (zero-cost tier). Azure tier: Azure Data Explorer (ADR-0007).
        CREATE TABLE ts_readings (
            organization_id uuid NOT NULL,
            machine_id      uuid NOT NULL,
            sensor_type     varchar(16) NOT NULL,
            ts              timestamptz NOT NULL,
            seq             bigint NOT NULL,
            value           double precision NOT NULL,
            quality         varchar(10) NOT NULL,
            PRIMARY KEY (machine_id, sensor_type, seq)          -- duplicate-event protection
        );
        CREATE INDEX ts_readings_machine_time ON ts_readings (machine_id, sensor_type, ts);
        CREATE INDEX ts_readings_brin ON ts_readings USING brin (ts);

        CREATE TABLE ts_minute (
            organization_id uuid NOT NULL,
            machine_id      uuid NOT NULL,
            sensor_type     varchar(16) NOT NULL,
            minute          timestamptz NOT NULL,
            n               integer NOT NULL,
            sum_value       double precision NOT NULL,
            min_value       double precision NOT NULL,
            max_value       double precision NOT NULL,
            PRIMARY KEY (machine_id, sensor_type, minute)
        );
    """)

    # ---------------------------------------------------------------- Postgres event bus
    op.execute("""
        CREATE TABLE bus_messages (
            seq               bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            id                uuid NOT NULL,
            queue             varchar(64) NOT NULL,
            message_key       varchar(200) NOT NULL,        -- ordering key (Service Bus SessionId)
            type              varchar(120) NOT NULL,
            organization_id   uuid,
            envelope          jsonb NOT NULL,                -- CloudEvent
            status            varchar(12) NOT NULL DEFAULT 'PENDING'
                                CHECK (status IN ('PENDING','DONE','DEAD')),
            attempts          integer NOT NULL DEFAULT 0,
            max_attempts      integer NOT NULL DEFAULT 5,
            available_at      timestamptz NOT NULL DEFAULT now(),
            last_error        text,
            created_at        timestamptz NOT NULL DEFAULT now(),
            completed_at      timestamptz,
            UNIQUE (queue, id)                               -- duplicate detection (MessageId)
        );
        CREATE INDEX bus_pending ON bus_messages (queue, message_key, seq) WHERE status = 'PENDING';
        CREATE INDEX bus_dead ON bus_messages (queue, created_at) WHERE status = 'DEAD';

        CREATE TABLE processed_messages (
            consumer     varchar(64) NOT NULL,
            message_id   uuid NOT NULL,
            processed_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (consumer, message_id)
        );
    """)

    # Cross-tenant registry for workers: what the stream processor needs to evaluate any tenant's telemetry.
    op.execute("""
        CREATE FUNCTION worker_machine_registry()
          RETURNS TABLE (machine_id uuid, organization_id uuid, factory_id uuid, line_id uuid,
                         machine_type text, operating_profile jsonb, target_units_per_hour integer,
                         scope_path ltree, last_seq bigint)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT m.id, m.organization_id, d.factory_id, m.line_id, mm.machine_type, mm.operating_profile,
                 l.target_units_per_hour, m.scope_path, s.last_seq
          FROM machines m
          JOIN production_lines l ON l.id = m.line_id
          JOIN departments d ON d.id = l.department_id
          JOIN machine_models mm ON mm.id = m.machine_model_id
          LEFT JOIN machine_state s ON s.machine_id = m.id
          WHERE m.archived_at IS NULL
        $$;
        REVOKE ALL ON FUNCTION worker_machine_registry() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION worker_machine_registry() TO fp_worker;
    """)

    for table in TENANT_TABLES:
        op.execute(f"""
            ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY tenant_isolation ON {table}
              USING (organization_id = app_current_org())
              WITH CHECK (organization_id = app_current_org());
        """)

    op.execute("""
        GRANT SELECT ON machine_state, ts_readings, ts_minute TO fp_app;
        GRANT SELECT, UPDATE ON machine_anomalies, incidents TO fp_app;
        GRANT INSERT ON bus_messages TO fp_app;                      -- the API may publish (outbox)
        GRANT SELECT, INSERT, UPDATE, DELETE ON machine_state, ts_readings, ts_minute,
              machine_anomalies, incidents TO fp_worker;
        GRANT SELECT, UPDATE, DELETE ON bus_messages TO fp_worker;
        GRANT SELECT, INSERT, DELETE ON processed_messages TO fp_worker;
    """)


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION IF EXISTS worker_machine_registry();
        DROP TABLE IF EXISTS processed_messages, bus_messages, ts_minute, ts_readings, machine_anomalies,
            incidents, machine_state CASCADE;
    """)
