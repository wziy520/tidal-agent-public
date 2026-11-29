"""Periodic subscription table (14 periodic business stories).

Route C originally created the table lazily from ``PgSubscriptionStore`` so
local PostgreSQL and CI stayed green before this migration landed.  The table
is now owned by Alembic and reaches a single head; the adapter keeps an
idempotent bootstrap for isolated test databases only.

The table deliberately references neither ``tasks`` nor ``tenants`` so the
migration has no ordering constraints and a subscription survives tenant
archival (the service enforces ownership on every read).

Revision ID: 0015_subscriptions
Revises: 0014_workflow_contract
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op

revision = "0015_subscriptions"
down_revision = "0014_workflow_contract"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute(
        """
CREATE TABLE IF NOT EXISTS subscriptions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL,
    workflow_id TEXT NOT NULL,
    title TEXT NOT NULL,
    task_type TEXT NOT NULL,
    cron TEXT NOT NULL,
    timezone TEXT NOT NULL,
    params JSONB NOT NULL DEFAULT '{}'::jsonb,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    next_run_at TIMESTAMPTZ,
    last_run_at TIMESTAMPTZ,
    last_task_id TEXT,
    last_error TEXT,
    run_count INTEGER NOT NULL DEFAULT 0,
    failure_count INTEGER NOT NULL DEFAULT 0,
    created_at TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL
)
"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_subscriptions_due "
        "ON subscriptions (next_run_at) WHERE enabled"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_subscriptions_owner "
        "ON subscriptions (tenant_id, owner_uid)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS subscriptions")