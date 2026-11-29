"""Merge the E1 organisation branch with the E2/E3/E4 linear branch.

The parallel workstreams produced independent heads (0002_org_abac and
0005_changesets).  A merge revision restores a single head so
``alembic upgrade head`` works for deployment commands and offline DDL tests,
while both branches still apply their own additive DDL.

Revision ID: 0006_merge_heads
Revises: 0002_org_abac, 0005_changesets
Create Date: 2026-11-22
"""

from __future__ import annotations

revision = "0006_merge_heads"
down_revision = ("0002_org_abac", "0005_changesets")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass