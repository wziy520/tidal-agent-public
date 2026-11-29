"""Review workbench + user feedback persistence (Spec 15).

* ``tasks``: add ``review_state`` / ``adopted_at`` so the artifact card state
  survives a round-trip and the task list can show the human decision.
* ``review_items``: one frozen artifact card per SUCCEEDED task.
* ``review_actions``: immutable adopt/reject/adopt-with-edits trail.
* ``feedback_records``: user-submitted time-saved/quality/usefulness feedback.

The bootstrap migration (0001) compiles the *current* SQLAlchemy metadata;
these API-layer tables are intentionally not folded into it, so every
statement is ``IF NOT EXISTS``-guarded and owns its own tables/indexes.

Revision ID: 0012_review_workbench
Revises: 0011_domain_audit_fixes
Create Date: 2026-11-23
"""

from __future__ import annotations

from alembic import op

revision = "0012_review_workbench"
down_revision = "0011_domain_audit_fixes"
branch_labels = None
depends_on = None

_REVIEW_STATES = "'pending','adopted','rejected','adopted_edited'"


def _add_check(name: str, table: str, expression: str) -> None:
    op.execute(
        f"""
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = '{name}'
    ) THEN
        ALTER TABLE {table}
            ADD CONSTRAINT {name} CHECK ({expression});
    END IF;
END $$;
"""
    )


def upgrade() -> None:
    op.execute(
        "ALTER TABLE tasks ADD COLUMN IF NOT EXISTS review_state TEXT"
    )
    op.execute(
        "ALTER TABLE tasks "
        "ADD COLUMN IF NOT EXISTS adopted_at TIMESTAMP WITH TIME ZONE"
    )
    _add_check(
        "ck_tasks_review_state",
        "tasks",
        f"review_state IS NULL OR review_state IN ({_REVIEW_STATES})",
    )

    op.execute(
        """
CREATE TABLE IF NOT EXISTS review_items (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL UNIQUE,
    tenant_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL,
    task_type TEXT NOT NULL,
    title TEXT NOT NULL,
    artifact_uri TEXT,
    diff_summary TEXT NOT NULL DEFAULT '',
    ai_self_review TEXT NOT NULL DEFAULT '',
    risk_level TEXT NOT NULL DEFAULT 'medium',
    state TEXT NOT NULL DEFAULT 'pending',
    edited_artifact TEXT,
    rejection_feedback TEXT,
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    updated_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    adopted_at TIMESTAMP WITH TIME ZONE,
    rejected_at TIMESTAMP WITH TIME ZONE,
    CONSTRAINT ck_review_items_risk
        CHECK (risk_level IN ('high','medium','low')),
    CONSTRAINT ck_review_items_state
        CHECK (state IN ('pending','adopted','rejected','adopted_edited'))
)
"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_items_owner_state "
        "ON review_items (owner_uid, state)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_items_tenant_created "
        "ON review_items (tenant_id, created_at)"
    )

    op.execute(
        """
CREATE TABLE IF NOT EXISTS review_actions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL,
    actor_uid TEXT NOT NULL,
    action TEXT NOT NULL,
    feedback TEXT NOT NULL DEFAULT '',
    rerun BOOLEAN NOT NULL DEFAULT FALSE,
    rerun_task_id TEXT,
    edited_artifact TEXT,
    request_id TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT ck_review_actions_action
        CHECK (action IN ('adopt','reject','adopt_with_edits'))
)
"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_review_actions_task "
        "ON review_actions (task_id, created_at)"
    )

    op.execute(
        """
CREATE TABLE IF NOT EXISTS feedback_records (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    tenant_id TEXT NOT NULL,
    owner_uid TEXT NOT NULL,
    time_saved_hours DOUBLE PRECISION,
    quality_rating SMALLINT,
    usefulness SMALLINT,
    suggestions TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP WITH TIME ZONE NOT NULL DEFAULT now(),
    CONSTRAINT ck_feedback_time_saved
        CHECK (time_saved_hours IS NULL OR time_saved_hours >= 0),
    CONSTRAINT ck_feedback_quality
        CHECK (quality_rating IS NULL OR quality_rating BETWEEN 1 AND 5),
    CONSTRAINT ck_feedback_usefulness
        CHECK (usefulness IS NULL OR usefulness BETWEEN 1 AND 5)
)
"""
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_feedback_task "
        "ON feedback_records (task_id, created_at)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_feedback_tenant_created "
        "ON feedback_records (tenant_id, created_at)"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS feedback_records")
    op.execute("DROP TABLE IF EXISTS review_actions")
    op.execute("DROP TABLE IF EXISTS review_items")
    op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_review_state")
    op.execute("ALTER TABLE tasks DROP COLUMN IF EXISTS adopted_at")
    op.execute("ALTER TABLE tasks DROP COLUMN IF EXISTS review_state")