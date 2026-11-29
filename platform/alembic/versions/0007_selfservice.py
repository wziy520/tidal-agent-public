"""E6b: personal access tokens and per-user MCP connector configuration.

Additive only: two new tables plus indexes.  PAT rows store SHA-256 hashes;
plaintext tokens are never persisted.  ``user_connector_config`` is bound to
``owner_uid`` and unique per ``(owner_uid, connector_id)``.

Revision ID: 0007_selfservice
Revises: 0006_merge_heads
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0007_selfservice"
down_revision = "0006_merge_heads"
branch_labels = None
depends_on = None

ALLOWED_SCOPES = (
    "tasks:read",
    "tasks:write",
    "credentials:read",
    "credentials:write",
    "mcp:configure",
    "settlements:read",
    "pats:manage",
)


def upgrade() -> None:
    op.create_table(
        "personal_access_token",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("token_hash", sa.Text(), nullable=False, unique=True),
        sa.Column(
            "scopes",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "tenant_id", sa.Text(), nullable=False, server_default=sa.text("''")
        ),
        sa.Column(
            "role", sa.Text(), nullable=False, server_default=sa.text("'employee'")
        ),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column(
            "revoked", sa.Boolean(), nullable=False, server_default=sa.text("false")
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "length(name) BETWEEN 1 AND 100", name="ck_pat_name"
        ),
        sa.CheckConstraint(
            "role IN ('employee','tenant-admin','platform-admin','auditor')",
            name="ck_pat_role",
        ),
        sa.CheckConstraint(
            "scopes <@ ARRAY["
            + ",".join(f"'{scope}'" for scope in ALLOWED_SCOPES)
            + "]::text[]",
            name="ck_pat_scopes",
        ),
    )
    op.create_index("idx_pat_owner", "personal_access_token", ["owner_uid"])
    op.create_index(
        "idx_pat_owner_active",
        "personal_access_token",
        ["owner_uid", "revoked"],
    )

    op.create_table(
        "user_connector_config",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("owner_uid", sa.Text(), nullable=False),
        sa.Column("connector_id", sa.Text(), nullable=False),
        sa.Column("credential_id", sa.Text()),
        sa.Column(
            "allowed_tools",
            postgresql.ARRAY(sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::text[]"),
        ),
        sa.Column(
            "defaults",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.text("now()"),
        ),
        sa.CheckConstraint(
            "length(connector_id) BETWEEN 1 AND 64",
            name="ck_user_connector_connector",
        ),
        sa.UniqueConstraint(
            "owner_uid",
            "connector_id",
            name="uq_user_connector_owner_connector",
        ),
    )
    op.create_index(
        "idx_user_connector_owner", "user_connector_config", ["owner_uid"]
    )


def downgrade() -> None:
    op.drop_index("idx_user_connector_owner", table_name="user_connector_config")
    op.drop_table("user_connector_config")
    op.drop_index("idx_pat_owner_active", table_name="personal_access_token")
    op.drop_index("idx_pat_owner", table_name="personal_access_token")
    op.drop_table("personal_access_token")