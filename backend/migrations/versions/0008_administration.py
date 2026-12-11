"""Administration (M8): simulator control, worker heartbeats, tenant queue statistics.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-11

* ``simulator_runs``: telemetry simulator runs requested from the web app (doc 05 §2.8). The API only records the
  request; the ``simulator`` worker (a Container Apps Job in Azure) claims it and streams telemetry, so the API
  never starts processes. Tenant table with forced RLS.
* ``simulator_claim_run``: hands the oldest queued run of any tenant to a runner. A run whose runner stopped
  reporting is marked FAILED rather than restarted: restarting would send its telemetry twice.
* ``worker_heartbeats``: one row per worker process (kind, instance, last seen). Platform data with no tenant
  content: service names, host names and counters.
* ``ts_minute_brin``: a BRIN index on ``minute`` for the ingest-rate series.
* ``bus_queue_stats`` / ``bus_dead_letters``: the caller's own tenant's view of the Postgres bus. ``bus_messages``
  stays worker-only (RLS-exempt, see tests/security/test_rls.py); these functions filter on ``app_current_org()``.
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

ORG_PATH_CHECK = "CHECK (subpath(scope_path, 0, 1) = text2ltree('o_' || replace(organization_id::text, '-', '')))"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE simulator_runs (
            id                 uuid PRIMARY KEY,
            organization_id    uuid NOT NULL REFERENCES organizations(id),
            factory_id         uuid,
            scenario           varchar(40) NOT NULL,
            seed               integer NOT NULL,
            duration_s         integer NOT NULL CHECK (duration_s BETWEEN 60 AND 86400),
            line_limit         integer CHECK (line_limit IS NULL OR line_limit BETWEEN 1 AND 100),
            status             varchar(12) NOT NULL DEFAULT 'QUEUED'
                                 CHECK (status IN ('QUEUED','RUNNING','STOPPING','COMPLETED','STOPPED','FAILED')),
            requested_by       uuid REFERENCES users(id),
            stop_requested_by  uuid REFERENCES users(id),
            machines           integer,
            messages_sent      bigint NOT NULL DEFAULT 0,
            simulated_s        integer NOT NULL DEFAULT 0,
            error              text,
            runner             varchar(120),
            queued_at          timestamptz NOT NULL DEFAULT now(),
            started_at         timestamptz,
            heartbeat_at       timestamptz,
            finished_at        timestamptz,
            scope_path         ltree NOT NULL,
            UNIQUE (organization_id, id),
            FOREIGN KEY (organization_id, factory_id) REFERENCES factories (organization_id, id),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX simulator_runs_recent ON simulator_runs (organization_id, queued_at DESC);
        CREATE INDEX simulator_runs_queued ON simulator_runs (queued_at) WHERE status = 'QUEUED';
        -- At most one active run per organization: concurrent runs would interleave on the same machines.
        CREATE UNIQUE INDEX simulator_runs_one_active ON simulator_runs (organization_id)
          WHERE status IN ('QUEUED','RUNNING','STOPPING');
        ALTER TABLE simulator_runs ENABLE ROW LEVEL SECURITY;
        ALTER TABLE simulator_runs FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON simulator_runs
          USING (organization_id = app_current_org())
          WITH CHECK (organization_id = app_current_org());
        GRANT SELECT, INSERT, UPDATE ON simulator_runs TO fp_app;

        CREATE FUNCTION simulator_claim_run(runner_name text, stale_s integer)
          RETURNS TABLE (run_id uuid, organization_id uuid)
          LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
        BEGIN
          UPDATE simulator_runs SET status = 'FAILED', finished_at = now(),
                 error = 'the runner stopped reporting; the run was not restarted, to avoid sending telemetry twice'
            WHERE status IN ('RUNNING','STOPPING') AND heartbeat_at < now() - make_interval(secs => stale_s);
          RETURN QUERY
          UPDATE simulator_runs r SET status = 'RUNNING', started_at = now(), heartbeat_at = now(),
                 runner = runner_name
          WHERE r.id = (SELECT s.id FROM simulator_runs s WHERE s.status = 'QUEUED'
                        ORDER BY s.queued_at LIMIT 1 FOR UPDATE SKIP LOCKED)
          RETURNING r.id, r.organization_id;
        END $$;
        REVOKE ALL ON FUNCTION simulator_claim_run(text, integer) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION simulator_claim_run(text, integer) TO fp_worker;

        CREATE TABLE worker_heartbeats (
            worker        varchar(40) NOT NULL,
            instance      varchar(160) NOT NULL,
            started_at    timestamptz NOT NULL,
            last_seen_at  timestamptz NOT NULL,
            details       jsonb NOT NULL DEFAULT '{{}}',
            PRIMARY KEY (worker, instance)
        );
        GRANT SELECT ON worker_heartbeats TO fp_app;
        GRANT INSERT, UPDATE, DELETE ON worker_heartbeats TO fp_worker;

        CREATE FUNCTION bus_queue_stats()
          RETURNS TABLE (queue text, pending bigint, dead bigint, oldest_pending_s double precision,
                         done_last_hour bigint)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT b.queue::text,
                 count(*) FILTER (WHERE b.status = 'PENDING'),
                 count(*) FILTER (WHERE b.status = 'DEAD'),
                 extract(epoch FROM now() - min(b.created_at) FILTER (WHERE b.status = 'PENDING'))::float8,
                 count(*) FILTER (WHERE b.status = 'DONE' AND b.completed_at > now() - interval '1 hour')
          FROM bus_messages b
          WHERE b.organization_id = app_current_org()
          GROUP BY b.queue
        $$;
        CREATE FUNCTION bus_dead_letters(max_rows integer)
          RETURNS TABLE (seq bigint, queue text, type text, attempts integer, last_error text,
                         created_at timestamptz, completed_at timestamptz)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT b.seq, b.queue::text, b.type::text, b.attempts, left(b.last_error, 500), b.created_at, b.completed_at
          FROM bus_messages b
          WHERE b.organization_id = app_current_org() AND b.status = 'DEAD'
          ORDER BY b.seq DESC LIMIT least(greatest(max_rows, 1), 200)
        $$;
        -- System Monitoring reads recent per-minute counts per tenant; BRIN keeps the cost on this write-heavy table low.
        CREATE INDEX ts_minute_brin ON ts_minute USING brin (minute);

        REVOKE ALL ON FUNCTION bus_queue_stats(), bus_dead_letters(integer) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION bus_queue_stats(), bus_dead_letters(integer) TO fp_app;
    """)


def downgrade() -> None:
    op.execute("""
        DROP INDEX IF EXISTS ts_minute_brin;
        DROP FUNCTION IF EXISTS bus_dead_letters(integer);
        DROP FUNCTION IF EXISTS bus_queue_stats();
        DROP TABLE IF EXISTS worker_heartbeats;
        DROP FUNCTION IF EXISTS simulator_claim_run(text, integer);
        DROP TABLE IF EXISTS simulator_runs;
    """)
