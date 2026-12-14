"""Milestone 9: hardening and observability.

* ``notifications``: a per-user in-app inbox. Written by the ``notifications`` consumer (incidents, approvals,
  actions) and by the API (break-glass); each user reads only their own (API filter on top of tenant RLS).
* ``break_glass_sessions``: time-boxed, read-only access by a platform admin to one organization (doc 03 note 13,
  docs/runbooks/break-glass.md). A tenant table: the organization sees every session that touched it.
  ``break_glass_resolve`` lets the API check a session before it knows the tenant; ``break_glass_mine`` lists a
  platform admin's own sessions across organizations.
* Dead-letter triage on the Postgres bus: ``DISCARDED`` status, resolution columns, and tenant-filtered
  ``bus_dead_letter`` (detail) and ``bus_dead_letter_resolve`` (replay or discard). ``bus_messages`` stays
  worker-only.
* The permission catalog gains ``system_monitoring:execute`` (Org Admin): replaying or discarding dead letters.
"""

from alembic import op

from factorypulse.authz.sync import sync_catalog

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def _rls(table: str) -> str:
    return f"""
        ALTER TABLE {table} ENABLE ROW LEVEL SECURITY;
        ALTER TABLE {table} FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON {table}
          USING (organization_id = app_current_org())
          WITH CHECK (organization_id = app_current_org());
    """


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE notifications (
            id               uuid PRIMARY KEY,
            organization_id  uuid NOT NULL REFERENCES organizations(id),
            user_id          uuid NOT NULL,
            kind             varchar(40) NOT NULL,
            severity         varchar(10) CHECK (severity IN ('INFO','LOW','MEDIUM','HIGH','CRITICAL')),
            title            varchar(300) NOT NULL,
            body             text,
            link             varchar(300),
            resource_type    varchar(40),
            resource_id      uuid,
            event_id         uuid NOT NULL,              -- the CloudEvent (or audit) that caused it: idempotency
            created_at       timestamptz NOT NULL DEFAULT now(),
            read_at          timestamptz,
            UNIQUE (organization_id, id),
            UNIQUE (user_id, event_id, kind),
            FOREIGN KEY (organization_id, user_id) REFERENCES users (organization_id, id)
        );
        CREATE INDEX notifications_inbox ON notifications (organization_id, user_id, created_at DESC);
        CREATE INDEX notifications_unread ON notifications (organization_id, user_id) WHERE read_at IS NULL;
        {_rls("notifications")}
        GRANT SELECT, INSERT ON notifications TO fp_app;
        GRANT UPDATE (read_at) ON notifications TO fp_app;

        CREATE TABLE break_glass_sessions (
            id               uuid PRIMARY KEY,
            organization_id  uuid NOT NULL REFERENCES organizations(id),
            user_id          uuid NOT NULL REFERENCES users(id),     -- the platform admin (another organization)
            reason           text NOT NULL CHECK (length(reason) BETWEEN 20 AND 1000),
            ticket           varchar(64) NOT NULL CHECK (length(ticket) >= 3),
            started_at       timestamptz NOT NULL DEFAULT now(),
            expires_at       timestamptz NOT NULL,
            ended_at         timestamptz,
            ended_by         uuid REFERENCES users(id),
            UNIQUE (organization_id, id),
            CHECK (expires_at > started_at AND expires_at <= started_at + interval '4 hours')
        );
        CREATE INDEX break_glass_recent ON break_glass_sessions (organization_id, started_at DESC);
        CREATE INDEX break_glass_user ON break_glass_sessions (user_id, started_at DESC);
        -- One open session per admin and organization.
        CREATE UNIQUE INDEX break_glass_one_open ON break_glass_sessions (user_id, organization_id)
          WHERE ended_at IS NULL;
        {_rls("break_glass_sessions")}
        GRANT SELECT, INSERT ON break_glass_sessions TO fp_app;
        GRANT UPDATE (ended_at, ended_by) ON break_glass_sessions TO fp_app;

        CREATE FUNCTION break_glass_resolve(p_session uuid, p_user uuid)
          RETURNS TABLE (organization_id uuid, expires_at timestamptz)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT s.organization_id, s.expires_at FROM break_glass_sessions s
          WHERE s.id = p_session AND s.user_id = p_user AND s.ended_at IS NULL AND s.expires_at > now()
        $$;
        CREATE FUNCTION break_glass_mine()
          RETURNS TABLE (id uuid, organization_id uuid, organization_name text, reason text, ticket text,
                         started_at timestamptz, expires_at timestamptz, ended_at timestamptz)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT s.id, s.organization_id, o.name::text, s.reason, s.ticket::text, s.started_at, s.expires_at,
                 s.ended_at
          FROM break_glass_sessions s JOIN organizations o ON o.id = s.organization_id
          WHERE app_is_platform_admin()
            AND s.user_id = nullif(current_setting('app.user_id', true), '')::uuid
          ORDER BY s.started_at DESC LIMIT 50
        $$;
        REVOKE ALL ON FUNCTION break_glass_resolve(uuid, uuid), break_glass_mine() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION break_glass_resolve(uuid, uuid), break_glass_mine() TO fp_app;

        ALTER TABLE bus_messages DROP CONSTRAINT bus_messages_status_check;
        ALTER TABLE bus_messages ADD CONSTRAINT bus_messages_status_check
          CHECK (status IN ('PENDING','DONE','DEAD','DISCARDED'));
        ALTER TABLE bus_messages
          ADD COLUMN replay_count integer NOT NULL DEFAULT 0,
          ADD COLUMN resolved_by  uuid,
          ADD COLUMN resolved_at  timestamptz;

        CREATE FUNCTION bus_dead_letter(p_seq bigint)
          RETURNS TABLE (seq bigint, queue text, type text, message_key text, attempts integer, max_attempts integer,
                         last_error text, envelope jsonb, created_at timestamptz, completed_at timestamptz,
                         replay_count integer)
          LANGUAGE sql STABLE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          SELECT b.seq, b.queue::text, b.type::text, b.message_key::text, b.attempts, b.max_attempts, b.last_error,
                 b.envelope, b.created_at, b.completed_at, b.replay_count
          FROM bus_messages b
          WHERE b.seq = p_seq AND b.organization_id = app_current_org() AND b.status = 'DEAD'
        $$;
        -- Replay: back to PENDING with a fresh attempt budget. Discard: kept for the record, never delivered.
        CREATE FUNCTION bus_dead_letter_resolve(p_seq bigint, p_action text, p_user uuid)
          RETURNS text
          LANGUAGE plpgsql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
        DECLARE q text;
        BEGIN
          IF p_action NOT IN ('REPLAY','DISCARD') THEN
            RAISE EXCEPTION 'unknown action %', p_action;
          END IF;
          UPDATE bus_messages b SET
                 status = CASE WHEN p_action = 'REPLAY' THEN 'PENDING' ELSE 'DISCARDED' END,
                 attempts = CASE WHEN p_action = 'REPLAY' THEN 0 ELSE b.attempts END,
                 available_at = now(),
                 completed_at = CASE WHEN p_action = 'REPLAY' THEN NULL ELSE now() END,
                 replay_count = b.replay_count + CASE WHEN p_action = 'REPLAY' THEN 1 ELSE 0 END,
                 resolved_by = p_user, resolved_at = now()
          WHERE b.seq = p_seq AND b.organization_id = app_current_org() AND b.status = 'DEAD'
          RETURNING b.queue INTO q;
          RETURN q;
        END $$;
        REVOKE ALL ON FUNCTION bus_dead_letter(bigint), bus_dead_letter_resolve(bigint, text, uuid) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION bus_dead_letter(bigint), bus_dead_letter_resolve(bigint, text, uuid) TO fp_app;
    """)
    sync_catalog(op.get_bind())  # system_monitoring:execute


def downgrade() -> None:
    op.execute("""
        DROP FUNCTION IF EXISTS bus_dead_letter_resolve(bigint, text, uuid);
        DROP FUNCTION IF EXISTS bus_dead_letter(bigint);
        UPDATE bus_messages SET status = 'DEAD' WHERE status = 'DISCARDED';
        ALTER TABLE bus_messages DROP COLUMN IF EXISTS replay_count, DROP COLUMN IF EXISTS resolved_by,
          DROP COLUMN IF EXISTS resolved_at;
        ALTER TABLE bus_messages DROP CONSTRAINT bus_messages_status_check;
        ALTER TABLE bus_messages ADD CONSTRAINT bus_messages_status_check CHECK (status IN ('PENDING','DONE','DEAD'));
        DROP FUNCTION IF EXISTS break_glass_mine();
        DROP FUNCTION IF EXISTS break_glass_resolve(uuid, uuid);
        DROP TABLE IF EXISTS break_glass_sessions;
        DROP TABLE IF EXISTS notifications;
    """)
