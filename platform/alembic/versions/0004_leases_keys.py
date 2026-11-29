"""E3: credential leases, sensitive-credential approvals and virtual keys.

Additive only: four new tables and their indexes.  Existing tables and enum
storage values are untouched, so downgrades are a clean drop.

Revision ID: 0004_leases_keys
Revises: 0003_sovereignty
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0004_leases_keys"
down_revision = "0003_sovereignty"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "credential_lease",
        sa.Column("lease_id", sa.Text(), primary_key=True),
        sa.Column("credential_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("host", sa.Text()),
        sa.Column(
            "scope",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("ttl_s", sa.Integer(), nullable=False),
        sa.Column("renew_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("max_renews", sa.Integer(), nullable=False, server_default=sa.text("3")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("revoke_reason", sa.Text()),
        sa.Column(
            "approval_ids",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.CheckConstraint(
            "status IN ('active','renewed','revoked','expired')",
            name="ck_credential_lease_status",
        ),
        sa.CheckConstraint("ttl_s > 0", name="ck_credential_lease_ttl"),
        sa.CheckConstraint(
            "renew_count >= 0 AND max_renews >= 0", name="ck_credential_lease_renews"
        ),
    )
    op.create_index("idx_credential_lease_task", "credential_lease", ["task_id"])
    op.create_index("idx_credential_lease_owner", "credential_lease", ["owner_uid"])
    op.create_index(
        "idx_credential_lease_credential", "credential_lease", ["credential_id"]
    )
    op.create_index(
        "idx_credential_lease_host_status", "credential_lease", ["host", "status"]
    )

    op.create_table(
        "sensitive_credential_policy",
        sa.Column("credential_id", sa.Text(), primary_key=True),
        sa.Column(
            "requires_approval",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "approver_roles",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{tenant-admin}'::text[]"),
        ),
        sa.Column(
            "dual_approval",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("max_ttl_s", sa.Integer(), nullable=False, server_default=sa.text("3600")),
        sa.CheckConstraint("max_ttl_s > 0", name="ck_sensitive_policy_ttl"),
    )

    op.create_table(
        "virtual_key",
        sa.Column("key_id", sa.Text(), primary_key=True),
        sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
        sa.Column("tier", sa.Text(), nullable=False),
        sa.Column("tenant_id", sa.Text()),
        sa.Column("task_id", sa.Text()),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("parent_key_id", sa.Text()),
        sa.Column(
            "allowed_models",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("budget", sa.Integer()),
        sa.Column("rpm", sa.Integer()),
        sa.Column("tpm", sa.Integer()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "tier IN ('root','tenant','task')", name="ck_virtual_key_tier"
        ),
    )
    op.create_index("idx_virtual_key_tenant", "virtual_key", ["tenant_id"])
    op.create_index("idx_virtual_key_parent", "virtual_key", ["parent_key_id"])

    op.create_table(
        "model_budget",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("tenant_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text()),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("period", sa.Text(), nullable=False),
        sa.Column("limit_tokens", sa.BigInteger(), nullable=False),
        sa.Column(
            "used_tokens", sa.BigInteger(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "period IN ('day','month','task_lifetime','minute')",
            name="ck_model_budget_period",
        ),
        sa.CheckConstraint(
            "limit_tokens > 0 AND used_tokens >= 0", name="ck_model_budget_amount"
        ),
        sa.UniqueConstraint(
            "tenant_id", "task_id", "model", "period", name="uq_model_budget_scope"
        ),
    )


def downgrade() -> None:
    op.drop_table("model_budget")
    op.drop_table("virtual_key")
    op.drop_table("sensitive_credential_policy")
    op.drop_table("credential_lease")