"""E8: durable WORM objects and sensitive-credential approvals.

Additive only: two new tables.  ``worm_object`` is append-only at the database
level (a trigger rejects UPDATE/DELETE) so audit anchors stay verifiable and
multi-replica visible across restarts.  ``credential_approval`` persists the
pending/approved/rejected decisions for sensitive credential leases.

Revision ID: 0008_worm_approvals
Revises: 0007_selfservice
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0008_worm_approvals"
down_revision = "0007_selfservice"
branch_labels = None
depends_on = None

_IMMUTABLE_FUNCTION = """
CREATE OR REPLACE FUNCTION tidal_worm_immutable() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'WORM object % is immutable (% rejected)',
        COALESCE(OLD.key, 'unknown'), TG_OP
        USING ERRCODE = 'insufficient_privilege';
END;
$$ LANGUAGE plpgsql;
"""


def upgrade() -> None:
    op.create_table(
        "worm_object",
        sa.Column("key", sa.Text(), primary_key=True),
        sa.Column("body", sa.LargeBinary(), nullable=False),
        sa.Column("sha256", sa.Text(), nullable=False),
        sa.Column("retain_until", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "lock_mode",
            sa.Text(),
            nullable=False,
            server_default=sa.text("'COMPLIANCE'"),
        ),
        sa.Column(
            "metadata",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "lock_mode IN ('COMPLIANCE','GOVERNANCE')",
            name="ck_worm_object_lock_mode",
        ),
    )
    op.create_index("ix_worm_object_retain", "worm_object", ["retain_until"])
    op.execute(_IMMUTABLE_FUNCTION)
    op.execute(
        "CREATE TRIGGER worm_object_immutable "
        "BEFORE UPDATE OR DELETE ON worm_object "
        "FOR EACH ROW EXECUTE FUNCTION tidal_worm_immutable()"
    )

    op.create_table(
        "credential_approval",
        sa.Column("approval_id", sa.Text(), primary_key=True),
        sa.Column("credential_id", sa.Text(), nullable=False),
        sa.Column("task_id", sa.Text(), nullable=False),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.Column("requested_ttl_s", sa.Integer(), nullable=False),
        sa.Column(
            "status", sa.Text(), nullable=False, server_default=sa.text("'pending'")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "approvals",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("decided_at", sa.DateTime(timezone=True)),
        sa.Column("consumed_by_lease_id", sa.Text()),
        sa.CheckConstraint(
            "status IN ('pending','approved','rejected','expired','consumed')",
            name="ck_credential_approval_status",
        ),
        sa.CheckConstraint(
            "requested_ttl_s > 0", name="ck_credential_approval_ttl"
        ),
    )
    op.create_index(
        "idx_credential_approval_task", "credential_approval", ["task_id"]
    )
    op.create_index(
        "idx_credential_approval_status",
        "credential_approval",
        ["status", "expires_at"],
    )


def downgrade() -> None:
    op.drop_index(
        "idx_credential_approval_status", table_name="credential_approval"
    )
    op.drop_index(
        "idx_credential_approval_task", table_name="credential_approval"
    )
    op.drop_table("credential_approval")
    op.execute("DROP TRIGGER IF EXISTS worm_object_immutable ON worm_object")
    op.execute("DROP FUNCTION IF EXISTS tidal_worm_immutable()")
    op.drop_index("ix_worm_object_retain", table_name="worm_object")
    op.drop_table("worm_object")