"""Sovereignty metadata: audit anchors and data classes (E2).

Additive only: two new tables plus indexes.  ``audit_anchor`` indexes the
signed daily Merkle roots; ``data_class`` stores classification metadata.  The
WORM copy remains the authoritative evidence (Object Lock in object storage).

Revision ID: 0003_sovereignty
Revises: 0001_initial
Create Date: 2026-11-22
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "0003_sovereignty"
down_revision = "0001_initial"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "audit_anchor",
        sa.Column("anchor_id", sa.String(160), primary_key=True),
        sa.Column("day", sa.Date(), nullable=False),
        sa.Column("start_entry_id", sa.String(64), nullable=False),
        sa.Column("end_entry_id", sa.String(64), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.Column("prev_root", sa.String(64), nullable=False),
        sa.Column("root", sa.String(64), nullable=False),
        sa.Column("signature", sa.Text(), nullable=False),
        sa.Column("key_ref", sa.Text(), nullable=False),
        sa.Column("signer_id", sa.String(128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "deleted_payloads",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_index("ix_audit_anchor_day", "audit_anchor", ["day"])
    op.create_index("ix_audit_anchor_root", "audit_anchor", ["root"], unique=True)

    op.create_table(
        "data_class",
        sa.Column("id", sa.String(128), primary_key=True),
        sa.Column("level", sa.String(4), nullable=False),
        sa.Column("zone", sa.String(4), nullable=False),
        sa.Column(
            "tags",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
        sa.Column("owner_bu", sa.String(128), nullable=True),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.Column(
            "export_controlled", sa.Boolean(), nullable=False, server_default="false"
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_data_class_level_zone", "data_class", ["level", "zone"])


def downgrade() -> None:
    op.drop_index("ix_data_class_level_zone", table_name="data_class")
    op.drop_table("data_class")
    op.drop_index("ix_audit_anchor_root", table_name="audit_anchor")
    op.drop_index("ix_audit_anchor_day", table_name="audit_anchor")
    op.drop_table("audit_anchor")