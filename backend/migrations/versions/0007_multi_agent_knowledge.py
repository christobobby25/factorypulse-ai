"""Multi-agent and MCP (M6): knowledge index, child runs.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-10

* ``knowledge_documents``: the local stand-in for the Azure AI Search ``knowledge`` index (doc 06 §6, ADR-0007).
  Full-text search (``tsvector`` + GIN) with the same mandatory tenant filter (forced RLS) and scope trimming.
* Specialist handoffs are child runs (``agent_runs.parent_run_id``) executed by the orchestrator's worker, so the
  claim function never hands out a child on its own.
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

ORG_PATH_CHECK = "CHECK (subpath(scope_path, 0, 1) = text2ltree('o_' || replace(organization_id::text, '-', '')))"


def upgrade() -> None:
    op.execute(f"""
        CREATE TABLE knowledge_documents (
            id               uuid PRIMARY KEY,
            organization_id  uuid NOT NULL REFERENCES organizations(id),
            doc_type         varchar(16) NOT NULL
                               CHECK (doc_type IN ('MANUAL','SOP','TROUBLESHOOTING','POSTMORTEM','WORK_NOTE')),
            machine_type     varchar(30),
            title            varchar(300) NOT NULL,
            content          text NOT NULL,                -- UNTRUSTED when it comes from people (work notes)
            source           varchar(200),
            scope_path       ltree NOT NULL,               -- org root (organization-wide) or a factory
            tsv              tsvector GENERATED ALWAYS AS (
                               setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                               setweight(to_tsvector('english', coalesce(machine_type, '')), 'B') ||
                               setweight(to_tsvector('english', content), 'C')) STORED,
            created_at       timestamptz NOT NULL DEFAULT now(),
            updated_at       timestamptz NOT NULL DEFAULT now(),
            UNIQUE (organization_id, id),
            {ORG_PATH_CHECK}
        );
        CREATE INDEX knowledge_documents_tsv ON knowledge_documents USING gin (tsv);
        CREATE INDEX knowledge_documents_scope ON knowledge_documents USING gist (scope_path);
        ALTER TABLE knowledge_documents ENABLE ROW LEVEL SECURITY;
        ALTER TABLE knowledge_documents FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON knowledge_documents
          USING (organization_id = app_current_org())
          WITH CHECK (organization_id = app_current_org());
        GRANT SELECT ON knowledge_documents TO fp_app;

        CREATE INDEX agent_runs_parent ON agent_runs (parent_run_id) WHERE parent_run_id IS NOT NULL;

        CREATE OR REPLACE FUNCTION agent_claim_run(lease_s integer)
          RETURNS TABLE (run_id uuid, organization_id uuid, attempt integer)
          LANGUAGE sql VOLATILE SECURITY DEFINER SET search_path = public, pg_temp AS $$
          UPDATE agent_runs r SET status = 'RUNNING', attempts = r.attempts + 1,
                 lease_expires_at = now() + make_interval(secs => lease_s),
                 started_at = coalesce(r.started_at, now()), updated_at = now()
          WHERE r.id = (SELECT id FROM agent_runs
                        WHERE parent_run_id IS NULL
                          AND (status = 'QUEUED' OR (status = 'RUNNING' AND lease_expires_at < now()))
                        ORDER BY queued_at LIMIT 1 FOR UPDATE SKIP LOCKED)
          RETURNING r.id, r.organization_id, r.attempts
        $$;
    """)


def downgrade() -> None:
    op.execute("""
        CREATE OR REPLACE FUNCTION agent_claim_run(lease_s integer)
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
        DROP INDEX IF EXISTS agent_runs_parent;
        DROP TABLE IF EXISTS knowledge_documents;
    """)
