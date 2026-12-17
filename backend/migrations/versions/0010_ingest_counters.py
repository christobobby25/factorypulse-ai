"""Ingest counters (M10).

``ts_ingest_minute``: readings stored per organization and minute. The ts-sink and the history backfill add to it
as they write ``ts_readings``. System Monitoring's ingest totals and hourly chart read it instead of summing
``ts_minute`` for a whole organization: in the large profile that was about 12M rows for 24 hours, and the
endpoint took over two minutes (docs/benchmarks.md §3).

Each row is one of ``shard`` 0-15 for an organization and minute. Every ts-sink batch adds to a counter, and
the consumers of all partitions run at once: with a single row per organization and minute they queued on it
(and deadlocked when two batches covered two organizations in opposite order). A batch picks a shard and takes
organizations and minutes in sorted order. Readers sum the shards: at most 16 x 1,440 rows a day.

The upgrade fills it from the existing minute rollups.
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE ts_ingest_minute (
            organization_id uuid NOT NULL,
            minute          timestamptz NOT NULL,
            shard           smallint NOT NULL DEFAULT 0 CHECK (shard BETWEEN 0 AND 15),
            readings        bigint NOT NULL,
            PRIMARY KEY (organization_id, minute, shard)
        );
        ALTER TABLE ts_ingest_minute ENABLE ROW LEVEL SECURITY;
        ALTER TABLE ts_ingest_minute FORCE ROW LEVEL SECURITY;
        CREATE POLICY tenant_isolation ON ts_ingest_minute
          USING (organization_id = app_current_org())
          WITH CHECK (organization_id = app_current_org());
        GRANT SELECT ON ts_ingest_minute TO fp_app;
        GRANT SELECT, INSERT, UPDATE, DELETE ON ts_ingest_minute TO fp_worker;

        INSERT INTO ts_ingest_minute (organization_id, minute, readings)
        SELECT organization_id, minute, sum(n) FROM ts_minute GROUP BY organization_id, minute;
    """)


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ts_ingest_minute")
