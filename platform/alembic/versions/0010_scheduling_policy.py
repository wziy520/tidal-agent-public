"""E7a: configurable scheduling policy and live-volume snapshot tables.

Additive only.  ``scheduling_policies`` stores one versioned JSONB document
(priority bands, task-type defaults, BU weights, volume control); the
version column is the optimistic-concurrency fence used by the admin API.
``scheduling_live`` holds the scheduler's latest per-cycle volume snapshot so
the apiserver can answer ``GET /api/v1/scheduling/live`` without Redis.

Revision ID: 0010_scheduling_policy
Revises: 0009_usage_token_split
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0010_scheduling_policy"
down_revision = "0009_usage_token_split"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "scheduling_policies",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("updated_by", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint("version >= 1", name="ck_scheduling_policy_version"),
        sa.CheckConstraint(
            "length(updated_by) > 0", name="ck_scheduling_policy_updated_by"
        ),
    )
    op.create_table(
        "scheduling_live",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
    )


def downgrade() -> None:
    op.drop_table("scheduling_live")
    op.drop_table("scheduling_policies")