"""Workflow approval gates: persistent task approval records.

Approval gates suspend a workflow until the listed approvers sign an action
bound to an args hash.  The record must survive sandbox restarts and be shared
by every API/runner replica, so it lives in PostgreSQL.

Revision ID: 0016_task_approvals
Revises: 0015_subscriptions
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op

revision = "0016_task_approvals"
down_revision = "0015_subscriptions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE IF NOT EXISTS task_approvals (
    approval_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL,
    action TEXT NOT NULL DEFAULT '',
    args_hash TEXT NOT NULL DEFAULT '',
    approvers JSONB NOT NULL DEFAULT '[]'::jsonb,
    approved_by JSONB NOT NULL DEFAULT '[]'::jsonb,
    required INTEGER NOT NULL DEFAULT 1,
    state TEXT NOT NULL DEFAULT 'pending',
    policy TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    token TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL,
    expires_at TIMESTAMPTZ NOT NULL
)
"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_task_approvals_task "
        "ON task_approvals (task_id, created_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS task_approvals")