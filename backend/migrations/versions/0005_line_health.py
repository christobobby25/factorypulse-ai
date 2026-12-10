"""Line health: availability from the minute rollup.

``ts_minute.running_n`` counts the readings in each minute whose message reported the machine RUNNING, so
availability over a period is ``sum(running_n) / sum(n)`` per machine (every message carries one reading per
sensor, so the sensor count cancels out). This mirrors ADX's ``LineHealth()`` function on the Postgres tier.

Revision ID: 0005
Revises: 0004
"""

from __future__ import annotations

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE ts_minute ADD COLUMN running_n integer NOT NULL DEFAULT 0")


def downgrade() -> None:
    op.execute("ALTER TABLE ts_minute DROP COLUMN IF EXISTS running_n")
