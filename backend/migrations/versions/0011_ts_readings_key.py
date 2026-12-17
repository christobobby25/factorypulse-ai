"""One B-tree on ts_readings (M10).

``ts_readings`` had two B-trees on almost the same keys: the primary key ``(machine_id, sensor_type, seq)``
(duplicate protection) and ``(machine_id, sensor_type, ts)`` (range queries). Every reading was written to both. The
key becomes ``(machine_id, sensor_type, ts)``, and the separate time index is dropped.

Duplicate protection is unchanged in effect: ``seq`` is ``ts`` divided by the reporting interval, so a replayed or
re-sent message has the same ``ts`` and is still rejected by ``ON CONFLICT DO NOTHING``. The stream-processor's
``seq`` high-water mark (``machine_state.last_seq``) is untouched.

Measured on the large profile (docs/benchmarks.md §4): ts-sink capacity per replica rose from about 5,200 to
7,000 msg/s; with two replicas, from 4,600 to about 10,000 msg/s (the second B-tree's WAL was what kept
replicas from scaling); 51M readings need 3.5 GB of index instead of 9.5 GB.
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        ALTER TABLE ts_readings DROP CONSTRAINT ts_readings_pkey;
        DROP INDEX IF EXISTS ts_readings_machine_time;
        CREATE UNIQUE INDEX ts_readings_key ON ts_readings (machine_id, sensor_type, ts);
        ALTER TABLE ts_readings ADD CONSTRAINT ts_readings_pkey PRIMARY KEY USING INDEX ts_readings_key;
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE ts_readings DROP CONSTRAINT ts_readings_pkey;
        ALTER TABLE ts_readings ADD PRIMARY KEY (machine_id, sensor_type, seq);
        CREATE INDEX ts_readings_machine_time ON ts_readings (machine_id, sensor_type, ts);
    """)
