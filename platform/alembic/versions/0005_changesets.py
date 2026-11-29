"""Multi-repo distribution plans and per-repository changesets (E4).

Additive only: two new tables plus indexes.  The legacy distribution tables
remain the source of truth for single-target flows.

Revision ID: 0005_changesets
Revises: 0004_leases_keys
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0005_changesets"
down_revision = "0004_leases_keys"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "distribution_plan",
        sa.Column("plan_id", sa.Text(), primary_key=True),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column(
            "targets",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column(
            "state", sa.Text(), nullable=False, server_default=sa.text("'draft'")
        ),
        sa.Column(
            "rate_limit_per_host",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("10"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('draft','previewing','previewed','executing',"
            "'delivered','partial','failed','cancelled')",
            name="ck_distribution_plan_state",
        ),
        sa.CheckConstraint(
            "rate_limit_per_host >= 1", name="ck_distribution_plan_rate"
        ),
    )
    op.create_index("idx_distribution_plan_task", "distribution_plan", ["task_id"])
    op.create_index("idx_distribution_plan_state", "distribution_plan", ["state"])

    op.create_table(
        "changeset",
        sa.Column("changeset_id", sa.Text(), primary_key=True),
        sa.Column("plan_id", sa.Text(), nullable=False),
        sa.Column("repo", sa.Text(), nullable=False),
        sa.Column("base_branch", sa.Text(), nullable=False),
        sa.Column("head_branch", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.Text()),
        sa.Column("pr_url", sa.Text()),
        sa.Column(
            "state", sa.Text(), nullable=False, server_default=sa.text("'pending'")
        ),
        sa.Column(
            "attempts", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("error", sa.Text()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "state IN ('pending','previewing','previewed','queued','executing',"
            "'open','merged','closed','failed','skipped')",
            name="ck_changeset_state",
        ),
        sa.CheckConstraint("attempts >= 0", name="ck_changeset_attempts"),
        sa.ForeignKeyConstraint(
            ["plan_id"], ["distribution_plan.plan_id"], ondelete="CASCADE"
        ),
    )
    op.create_index("idx_changeset_plan", "changeset", ["plan_id"])
    op.create_index("idx_changeset_state", "changeset", ["state"])


def downgrade() -> None:
    op.drop_index("idx_changeset_state", table_name="changeset")
    op.drop_index("idx_changeset_plan", table_name="changeset")
    op.drop_table("changeset")
    op.drop_index("idx_distribution_plan_state", table_name="distribution_plan")
    op.drop_index("idx_distribution_plan_task", table_name="distribution_plan")
    op.drop_table("distribution_plan")