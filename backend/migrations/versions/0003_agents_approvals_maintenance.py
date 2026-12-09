"""Agents, approvals (with separation of duties in the database), maintenance work orders, shutdown records.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09
"""

from alembic import op

from factorypulse.agents.definitions import sync_definitions_sync

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

TENANT_TABLES = [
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
    # ------------------------------------------------------------------ agents
    op.execute(f"""
        -- Global (not tenant) registry of agent versions. Activation is a flag; runs record the exact row.
        CREATE TABLE agent_definitions (
            id               uuid PRIMARY KEY,
            agent_key        varchar(40) NOT NULL,
            version          varchar(20) NOT NULL,
            model_deployment varchar(120) NOT NULL,
            prompt_sha256    char(64) NOT NULL,
            tool_keys        text[] NOT NULL,
            limits           jsonb NOT NULL,
            active           boolean NOT NULL DEFAULT false,
            created_at       timestamptz NOT NULL DEFAULT now(),
            UNIQUE (agent_key, version)
        );
        CREATE UNIQUE INDEX agent_definitions_one_active ON agent_definitions (agent_key) WHERE active;

        -- Agents may read and propose; they can never approve, delete, or touch identity or the audit log
        -- (doc 03 §4). Enforced here as well as in code.
        CREATE FUNCTION agent_permissions_ok(perms text[]) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
          SELECT coalesce(bool_and(p !~ ':(approve|delete)$' AND p !~ '^(user|role_assignment|audit_event):'), true)
          FROM unnest(perms) p
        $$;

        CREATE TABLE agent_principals (
            id                  uuid PRIMARY KEY,
            organization_id     uuid NOT NULL REFERENCES organizations(id),
            agent_key           varchar(40) NOT NULL,
            display_name        varchar(200) NOT NULL,
            allowed_permissions text[] NOT NULL CHECK (agent_permissions_ok(allowed_permissions)),
            created_at          timestamptz NOT NULL DEFAULT now(),
            UNIQUE (organization_id, agent_key),
            UNIQUE (organization_id, id)
        );

        CREATE TABLE agent_runs (
            id                   uuid PRIMARY KEY,
            organization_id      uuid NOT NULL,
            agent_definition_id  uuid NOT NULL REFERENCES agent_definitions(id),
            agent_key            varchar(40) NOT NULL,
            parent_run_id        uuid,
            incident_id          uuid,
            trigger              varchar(10) NOT NULL CHECK (trigger IN ('INCIDENT','USER','SCHEDULE')),
            initiated_by_user_id uuid,
            agent_principal_id   uuid,
            status               varchar(16) NOT NULL DEFAULT 'QUEUED' CHECK (status IN
                                   ('QUEUED','RUNNING','SUCCEEDED','FAILED','TIMED_OUT','CANCELLED','BUDGET_EXCEEDED')),
            idempotency_key      varchar(200) NOT NULL,
            input                jsonb NOT NULL DEFAULT '{{}}',
            output               jsonb,
            error                text,
            prompt_tokens        integer NOT NULL DEFAULT 0,
            completion_tokens    integer NOT NULL DEFAULT 0,
            cost_usd             numeric(12,6) NOT NULL DEFAULT 0,
            step_count           integer NOT NULL DEFAULT 0,
            attempts             integer NOT NULL DEFAULT 0,
            cancel_requested     boolean NOT NULL DEFAULT false,
            lease_expires_at     timestamptz,
            trace_id             varchar(32),
            scope_path           ltree NOT NULL,
            queued_at            timestamptz NOT NULL DEFAULT now(),
            started_at           timestamptz,
            ended_at             timestamptz,
            updated_at           timestamptz NOT NULL DEFAULT now(),
            version              integer NOT NULL DEFAULT 1,
            FOREIGN KEY (organization_id, incident_id) REFERENCES incidents (organization_id, id),
            FOREIGN KEY (organization_id, initiated_by_user_id) REFERENCES users (organization_id, id),
            FOREIGN KEY (organization_id, agent_principal_id) REFERENCES agent_principals (organization_id, id),
            FOREIGN KEY (organization_id, parent_run_id) REFERENCES agent_runs (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, idempotency_key),
            CHECK (trigger <> 'USER' OR initiated_by_user_id IS NOT NULL),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON agent_runs (organization_id, queued_at DESC);
        CREATE INDEX ON agent_runs (organization_id, incident_id);
        CREATE INDEX agent_runs_claimable ON agent_runs (queued_at) WHERE status IN ('QUEUED','RUNNING');
        CREATE INDEX ON agent_runs USING gist (scope_path);

        CREATE TABLE agent_steps (
            id                uuid PRIMARY KEY,
            organization_id   uuid NOT NULL,
            agent_run_id      uuid NOT NULL,
            attempt           integer NOT NULL,
            seq               integer NOT NULL,
            kind              varchar(12) NOT NULL CHECK (kind IN ('MODEL_CALL','TOOL_CALL','HANDOFF','GUARDRAIL')),
            tool_key          varchar(60),
            tool_call_id      varchar(80),
            arguments         jsonb,
            result_summary    jsonb,
            authz_decision    varchar(5) CHECK (authz_decision IN ('ALLOW','DENY')),
            latency_ms        integer,
            error             text,
            model             varchar(120),
            prompt_tokens     integer NOT NULL DEFAULT 0,
            completion_tokens integer NOT NULL DEFAULT 0,
            created_at        timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (organization_id, agent_run_id) REFERENCES agent_runs (organization_id, id) ON DELETE CASCADE,
            UNIQUE (agent_run_id, attempt, seq)
        );
    """)

    # ------------------------------------------------------------------ approvals
    op.execute(f"""
        CREATE TABLE approval_requests (
            id                       uuid PRIMARY KEY,
            organization_id          uuid NOT NULL,
            action_type              varchar(30) NOT NULL CHECK (action_type IN ('MACHINE_SHUTDOWN',
                                       'MAINTENANCE_WORK_ORDER','SCHEDULE_CHANGE','PURCHASE_REQUEST',
                                       'INVENTORY_ADJUSTMENT')),
            title                    varchar(300) NOT NULL,
            scope_path               ltree NOT NULL,
            machine_id               uuid,
            incident_id              uuid,
            payload                  jsonb NOT NULL,
            status                   varchar(18) NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','APPROVED',
                                       'REJECTED','EXPIRED','EXECUTED','EXECUTION_FAILED','CANCELLED')),
            risk_level               varchar(10) NOT NULL CHECK (risk_level IN ('LOW','MEDIUM','HIGH','CRITICAL')),
            required_approvals       integer NOT NULL DEFAULT 1 CHECK (required_approvals BETWEEN 1 AND 3),
            requested_by_user_id     uuid,
            proposed_by_agent_run_id uuid,
            initiating_user_id       uuid,
            justification            text NOT NULL,
            evidence                 jsonb NOT NULL DEFAULT '[]',
            expires_at               timestamptz NOT NULL,
            idempotency_key          varchar(300),
            decided_at               timestamptz,
            executed_at              timestamptz,
            execution_result         jsonb,
            execution_attempts       integer NOT NULL DEFAULT 0,
            created_at               timestamptz NOT NULL DEFAULT now(),
            updated_at               timestamptz NOT NULL DEFAULT now(),
            version                  integer NOT NULL DEFAULT 1,
            FOREIGN KEY (organization_id, requested_by_user_id) REFERENCES users (organization_id, id),
            FOREIGN KEY (organization_id, initiating_user_id) REFERENCES users (organization_id, id),
            FOREIGN KEY (organization_id, proposed_by_agent_run_id) REFERENCES agent_runs (organization_id, id),
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id),
            FOREIGN KEY (organization_id, incident_id) REFERENCES incidents (organization_id, id),
            UNIQUE (organization_id, id),
            CHECK (requested_by_user_id IS NOT NULL OR proposed_by_agent_run_id IS NOT NULL),
            {ORG_PATH_CHECK}
        );
        CREATE UNIQUE INDEX approval_requests_idem ON approval_requests (organization_id, idempotency_key)
          WHERE idempotency_key IS NOT NULL;
        CREATE INDEX ON approval_requests (organization_id, status, created_at DESC);
        CREATE INDEX ON approval_requests (organization_id, incident_id);
        CREATE INDEX approval_requests_expiring ON approval_requests (expires_at) WHERE status = 'PENDING';
        CREATE INDEX ON approval_requests USING gist (scope_path);

        CREATE TABLE approval_decisions (
            id                  uuid PRIMARY KEY,
            organization_id     uuid NOT NULL,
            approval_request_id uuid NOT NULL,
            decided_by_user_id  uuid NOT NULL,          -- a human, always (agents are not users)
            decision            varchar(8) NOT NULL CHECK (decision IN ('APPROVE','REJECT')),
            comment             text,
            decided_at          timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (organization_id, approval_request_id) REFERENCES approval_requests (organization_id, id),
            FOREIGN KEY (organization_id, decided_by_user_id) REFERENCES users (organization_id, id),
            UNIQUE (approval_request_id, decided_by_user_id)    -- one vote per approver
        );

        -- Separation of duties, enforced in the database as well as the API (doc 03 §5).
        CREATE FUNCTION approval_decision_sod() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE r approval_requests;
        BEGIN
          SELECT * INTO r FROM approval_requests WHERE id = NEW.approval_request_id FOR UPDATE;
          IF r.status <> 'PENDING' THEN
            RAISE EXCEPTION 'approval request is %', r.status USING ERRCODE = 'check_violation';
          END IF;
          IF r.expires_at <= now() THEN
            RAISE EXCEPTION 'approval request has expired' USING ERRCODE = 'check_violation';
          END IF;
          IF NEW.decided_by_user_id = r.requested_by_user_id THEN
            RAISE EXCEPTION 'separation of duties: requester cannot decide' USING ERRCODE = 'check_violation';
          END IF;
          IF r.risk_level IN ('HIGH','CRITICAL') AND NEW.decided_by_user_id = r.initiating_user_id THEN
            RAISE EXCEPTION 'separation of duties: initiator of the proposing agent run cannot decide'
              USING ERRCODE = 'check_violation';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER approval_decision_sod BEFORE INSERT ON approval_decisions
          FOR EACH ROW EXECUTE FUNCTION approval_decision_sod();
        CREATE FUNCTION approval_decisions_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'approval decisions are immutable' USING ERRCODE = 'check_violation'; END $$;
        CREATE TRIGGER approval_decisions_immutable BEFORE UPDATE OR DELETE ON approval_decisions
          FOR EACH ROW EXECUTE FUNCTION approval_decisions_immutable();

        -- State machine (doc 03 §5). Any other transition is a bug or an attack.
        CREATE FUNCTION approval_status_transition() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
          IF NEW.status = OLD.status THEN RETURN NEW; END IF;
          IF (OLD.status, NEW.status) NOT IN (
              ('PENDING','APPROVED'), ('PENDING','REJECTED'), ('PENDING','EXPIRED'), ('PENDING','CANCELLED'),
              ('APPROVED','EXECUTED'), ('APPROVED','EXECUTION_FAILED'), ('EXECUTION_FAILED','APPROVED')) THEN
            RAISE EXCEPTION 'invalid approval transition % -> %', OLD.status, NEW.status
              USING ERRCODE = 'check_violation';
          END IF;
          IF NEW.status = 'APPROVED' AND OLD.status = 'PENDING' AND (
              SELECT count(*) FROM approval_decisions
              WHERE approval_request_id = NEW.id AND decision = 'APPROVE') < NEW.required_approvals THEN
            RAISE EXCEPTION 'approval requires % approvals', NEW.required_approvals USING ERRCODE = 'check_violation';
          END IF;
          RETURN NEW;
        END $$;
        CREATE TRIGGER approval_status_transition BEFORE UPDATE OF status ON approval_requests
          FOR EACH ROW EXECUTE FUNCTION approval_status_transition();
    """)

    # ------------------------------------------------------------------ maintenance
    op.execute(f"""
        CREATE TABLE technicians (
            id              uuid PRIMARY KEY,
            organization_id uuid NOT NULL,
            user_id         uuid,
            factory_id      uuid NOT NULL,
            name            varchar(200) NOT NULL,
            skills          text[] NOT NULL DEFAULT '{{}}',
            shift           varchar(10) NOT NULL DEFAULT 'DAY' CHECK (shift IN ('DAY','SWING','NIGHT')),
            available       boolean NOT NULL DEFAULT true,
            scope_path      ltree NOT NULL,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, user_id) REFERENCES users (organization_id, id),
            FOREIGN KEY (organization_id, factory_id) REFERENCES factories (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, user_id),
            {ORG_PATH_CHECK}
        );

        CREATE TABLE maintenance_work_orders (
            id                     uuid PRIMARY KEY,
            organization_id        uuid NOT NULL,
            wo_number              varchar(20) NOT NULL,
            machine_id             uuid NOT NULL,
            incident_id            uuid,
            approval_request_id    uuid UNIQUE,          -- executed exactly once per approval
            assigned_technician_id uuid,
            type                   varchar(12) NOT NULL
                                     CHECK (type IN ('PREVENTIVE','CORRECTIVE','PREDICTIVE','INSPECTION')),
            priority               varchar(2) NOT NULL CHECK (priority IN ('P1','P2','P3','P4')),
            status                 varchar(12) NOT NULL CHECK (status IN
                                     ('REQUESTED','APPROVED','SCHEDULED','IN_PROGRESS','COMPLETED','CANCELLED')),
            title                  varchar(300) NOT NULL,
            description            text NOT NULL,
            due_at                 timestamptz,
            started_at             timestamptz,
            completed_at           timestamptz,
            resolution_notes       text,
            labor_hours            numeric(6,2) CHECK (labor_hours >= 0),
            scope_path             ltree NOT NULL,
            {AUDIT_COLS},
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id),
            FOREIGN KEY (organization_id, incident_id) REFERENCES incidents (organization_id, id),
            FOREIGN KEY (organization_id, approval_request_id) REFERENCES approval_requests (organization_id, id),
            FOREIGN KEY (organization_id, assigned_technician_id) REFERENCES technicians (organization_id, id),
            UNIQUE (organization_id, id),
            UNIQUE (organization_id, wo_number),
            CHECK (status <> 'COMPLETED' OR completed_at IS NOT NULL),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX ON maintenance_work_orders (organization_id, status, created_at DESC);
        CREATE INDEX ON maintenance_work_orders (organization_id, machine_id, created_at DESC);
        CREATE INDEX ON maintenance_work_orders USING gist (scope_path);

        -- A shutdown *record*: the system orders and tracks it; the physical stop happens on the shop floor.
        CREATE TABLE machine_shutdowns (
            id                  uuid PRIMARY KEY,
            organization_id     uuid NOT NULL,
            machine_id          uuid NOT NULL,
            incident_id         uuid,
            approval_request_id uuid NOT NULL UNIQUE,
            reason              text NOT NULL,
            status              varchar(10) NOT NULL DEFAULT 'ORDERED' CHECK (status IN ('ORDERED','COMPLETED')),
            ordered_at          timestamptz NOT NULL DEFAULT now(),
            scope_path          ltree NOT NULL,
            FOREIGN KEY (organization_id, machine_id) REFERENCES machines (organization_id, id),
            FOREIGN KEY (organization_id, incident_id) REFERENCES incidents (organization_id, id),
            FOREIGN KEY (organization_id, approval_request_id) REFERENCES approval_requests (organization_id, id),
            {ORG_PATH_CHECK}
        );

        -- Per-tenant counters for human-readable numbers (WO-000123) without leaking cross-tenant volume.
        CREATE TABLE org_counters (
            organization_id uuid NOT NULL REFERENCES organizations(id),
            name            varchar(40) NOT NULL,
            value           bigint NOT NULL,
            PRIMARY KEY (organization_id, name)
        );

        -- Idempotency-Key replay store (doc 05 §1): 24 h per (principal, key).
        CREATE TABLE api_idempotency (
            organization_id uuid NOT NULL,
            principal_id    uuid NOT NULL,
            key             varchar(200) NOT NULL,
            request_hash    char(64) NOT NULL,
            status_code     integer NOT NULL,
            response        jsonb NOT NULL,
            created_at      timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (principal_id, key)
        );
    """)

    # ------------------------------------------------------------------ cross-tenant worker functions
    op.execute("""
        -- Agent worker: lease the oldest runnable run of any tenant (crashed workers' leases expire).
        CREATE FUNCTION agent_claim_run(lease_s integer)
          RETURNS TABLE (run_id uuid, organization_id uuid, attempt integer)
          LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          UPDATE agent_runs r SET status = 'RUNNING', attempts = r.attempts + 1,
                 lease_expires_at = now() + make_interval(secs => lease_s),
                 started_at = coalesce(r.started_at, now()), updated_at = now()
          WHERE r.id = (SELECT id FROM agent_runs
                        WHERE status = 'QUEUED' OR (status = 'RUNNING' AND lease_expires_at < now())
                        ORDER BY queued_at LIMIT 1 FOR UPDATE SKIP LOCKED)
          RETURNING r.id, r.organization_id, r.attempts
        $$;

        -- Executor timer: expire pending approvals past their deadline, with an audit event each.
        CREATE FUNCTION approvals_expire() RETURNS integer
          LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
        DECLARE r record; n integer := 0;
        BEGIN
          FOR r IN SELECT id, organization_id FROM approval_requests
                   WHERE status = 'PENDING' AND expires_at <= now() FOR UPDATE SKIP LOCKED LOOP
            UPDATE approval_requests SET status = 'EXPIRED', updated_at = now(), version = version + 1
              WHERE id = r.id;
            INSERT INTO audit_events (organization_id, actor_type, action, resource_type, resource_id, outcome,
                                      details)
              VALUES (r.organization_id, 'SYSTEM', 'approval.expire', 'approval_request', r.id, 'SUCCESS', '{}');
            n := n + 1;
          END LOOP;
          RETURN n;
        END $$;

        REVOKE ALL ON FUNCTION agent_claim_run(integer), approvals_expire() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION agent_claim_run(integer), approvals_expire() TO fp_worker;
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
        GRANT SELECT ON agent_definitions, agent_principals, agent_steps, machine_shutdowns TO fp_app;
        GRANT SELECT, INSERT, UPDATE ON agent_runs, approval_requests, maintenance_work_orders TO fp_app;
        GRANT SELECT, INSERT ON approval_decisions TO fp_app;
        GRANT SELECT, UPDATE ON technicians TO fp_app;
        GRANT SELECT, INSERT, UPDATE ON org_counters TO fp_app;
        GRANT SELECT, INSERT, DELETE ON api_idempotency TO fp_app;
        GRANT INSERT, UPDATE ON agent_definitions TO fp_worker;
        GRANT INSERT ON agent_principals, agent_steps, machine_shutdowns TO fp_worker;
        GRANT INSERT ON technicians TO fp_worker;
        -- The API publishes with INSERT ... ON CONFLICT (queue, id) DO NOTHING (outbox duplicate detection),
        -- which needs SELECT on the conflict target: these two columns only, never envelopes.
        GRANT SELECT (queue, id) ON bus_messages TO fp_app;
    """)
    # Register the agent versions this code ships with (workers also sync at start-up).
    sync_definitions_sync(op.get_bind())


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION IF EXISTS agent_claim_run(integer), approvals_expire();
        DROP TABLE IF EXISTS api_idempotency, org_counters, machine_shutdowns, maintenance_work_orders, technicians,
            approval_decisions, approval_requests, agent_steps, agent_runs, agent_principals, agent_definitions
            CASCADE;
        DROP FUNCTION IF EXISTS approval_decision_sod(), approval_decisions_immutable(), approval_status_transition(),
            agent_permissions_ok(text[]);
    """)
