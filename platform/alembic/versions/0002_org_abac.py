"""Organisation, membership, grants, clearance and quota tree (E1).

Additive only: five new tables plus indexes.  No existing table or enum value
is touched, so old data and old API responses are unchanged.

Revision ID: 0002_org_abac
Revises: 0001_initial
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0002_org_abac"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "org_unit",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("parent_id", sa.Text()),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("path", sa.Text(), nullable=False, unique=True),
        sa.Column("cost_center", sa.Text()),
        sa.Column("data_domain", sa.Text()),
        sa.Column("sovereignty_profile", sa.Text()),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'active'")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "kind IN ('group','bg','bu','division','dept','section')",
            name="ck_org_unit_kind",
        ),
        sa.CheckConstraint(
            "status IN ('active','archived')", name="ck_org_unit_status"
        ),
    )
    op.create_index("idx_org_unit_parent", "org_unit", ["parent_id"])
    op.create_index("idx_org_unit_path", "org_unit", ["path"])

    op.create_table(
        "membership",
        sa.Column("uid", sa.Text(), primary_key=True),
        sa.Column("org_unit_id", sa.Text(), nullable=False),
        sa.Column("title", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column(
            "employment_type",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'full_time'"),
        ),
        sa.Column("valid_from", sa.DateTime(timezone=True), nullable=False),
        sa.Column("valid_to", sa.DateTime(timezone=True)),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'active'")
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "employment_type IN ('full_time','contractor','intern')",
            name="ck_membership_employment",
        ),
        sa.CheckConstraint(
            "status IN ('active','suspended','terminated')",
            name="ck_membership_status",
        ),
        sa.ForeignKeyConstraint(["org_unit_id"], ["org_unit.id"], ondelete="RESTRICT"),
    )
    op.create_index("idx_membership_org", "membership", ["org_unit_id"])

    op.create_table(
        "project_grant",
        sa.Column("uid", sa.Text(), primary_key=True),
        sa.Column("project_id", sa.Text(), primary_key=True),
        sa.Column(
            "role", sa.Text(), nullable=False, server_default=sa.text("'viewer'")
        ),
        sa.Column(
            "data_levels",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{L2}'::text[]"),
        ),
        sa.Column(
            "need_to_know",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("sponsor", sa.Text(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "role IN ('viewer','contributor','reviewer','owner')",
            name="ck_project_grant_role",
        ),
    )
    op.create_index(
        "idx_project_grant_uid_expires", "project_grant", ["uid", "expires_at"]
    )

    op.create_table(
        "clearance",
        sa.Column("uid", sa.Text(), primary_key=True),
        sa.Column("scope", sa.Text(), primary_key=True),
        sa.Column("level", sa.Text(), nullable=False),
        sa.Column("basis", sa.Text(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "level IN ('L1','L2','L3','L4')", name="ck_clearance_level"
        ),
    )
    op.create_index(
        "idx_clearance_uid_expires", "clearance", ["uid", "expires_at"]
    )

    op.create_table(
        "org_quota",
        sa.Column("org_unit_id", sa.Text(), primary_key=True),
        sa.Column("parent_id", sa.Text()),
        sa.Column("max_concurrent", sa.Integer()),
        sa.Column("daily_cpu_hours", sa.Double()),
        sa.Column("daily_tokens", sa.BigInteger()),
        sa.Column(
            "weight", sa.Double(), nullable=False, server_default=sa.text("1.0")
        ),
        sa.Column(
            "borrow_limit", sa.Double(), nullable=False, server_default=sa.text("0.0")
        ),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["org_unit_id"], ["org_unit.id"], ondelete="CASCADE"
        ),
        sa.CheckConstraint(
            "max_concurrent IS NULL OR max_concurrent >= 0",
            name="ck_org_quota_concurrent",
        ),
        sa.CheckConstraint(
            "daily_cpu_hours IS NULL OR daily_cpu_hours >= 0",
            name="ck_org_quota_cpu",
        ),
        sa.CheckConstraint(
            "daily_tokens IS NULL OR daily_tokens >= 0",
            name="ck_org_quota_tokens",
        ),
        sa.CheckConstraint("weight > 0", name="ck_org_quota_weight"),
        sa.CheckConstraint("borrow_limit >= 0", name="ck_org_quota_borrow"),
    )


def downgrade() -> None:
    op.drop_table("org_quota")
    op.drop_index("idx_clearance_uid_expires", table_name="clearance")
    op.drop_table("clearance")
    op.drop_index("idx_project_grant_uid_expires", table_name="project_grant")
    op.drop_table("project_grant")
    op.drop_index("idx_membership_org", table_name="membership")
    op.drop_table("membership")
    op.drop_index("idx_org_unit_path", table_name="org_unit")
    op.drop_index("idx_org_unit_parent", table_name="org_unit")
    op.drop_table("org_unit")