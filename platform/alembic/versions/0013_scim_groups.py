"""SCIM 2.0 groups persistence (D5).

Group membership previously lived in an in-memory/Redis access store.  The
enterprise IdP sync contract needs a durable, replica-consistent table owned by
the API server, so the production ``RepoBundle`` injects ``PgScimGroupStore``.

``display_name`` is unique because SCIM ``displayName eq`` lookups and create
conflict checks must be race-free; the router still returns the SCIM 409 on a
unique violation.

Revision ID: 0013_scim_groups
Revises: 0012_review_workbench
Create Date: 2026-11-23
"""

from __future__ import annotations

from alembic import op

revision = "0013_scim_groups"
down_revision = "0012_review_workbench"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE IF NOT EXISTS scim_groups (
    group_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    external_id TEXT,
    members TEXT[] NOT NULL DEFAULT '{}',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT uq_scim_groups_display_name UNIQUE (display_name)
)
"""
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS scim_groups")