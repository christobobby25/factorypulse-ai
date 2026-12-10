"""Trace context on rows that wait between processes.

An agent run is created by one consumer and executed later by a claim loop; an approval request waits for a
person. Both keep the W3C traceparent of the span that created them, so execution continues the original trace
(reading → anomaly → incident → agent run → approval → execution) instead of starting a new one.

Revision ID: 0004
Revises: 0003
"""

from __future__ import annotations

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # 55 = len("00-<32 hex>-<16 hex>-<2 hex>"). Table-level grants from 0003 already cover new columns.
    op.execute("""
        ALTER TABLE agent_runs ADD COLUMN traceparent varchar(55);
        ALTER TABLE approval_requests ADD COLUMN traceparent varchar(55);
    """)


def downgrade() -> None:
    op.execute("""
        ALTER TABLE approval_requests DROP COLUMN IF EXISTS traceparent;
        ALTER TABLE agent_runs DROP COLUMN IF EXISTS traceparent;
    """)
