"""Workflow submission contract, clearance floor and batch lineage.

* ``tasks.clearance``: the server-resolved WorkflowDef clearance floor.  It is
  persisted so the Job spec, egress, distributor and review workbench never
  fall back to the ``data_level`` default (P0-5).
* ``tasks.reviewer_uid``: independent reviewer for L3/L4 tasks (P0-7).
* ``tasks.batch_id`` / ``batch_index`` / ``batch_size`` / ``parent_task_id``:
  one row per expanded batch/matrix child (US-101/103/106/425).

Every statement is ``IF NOT EXISTS``-guarded: the bootstrap migration compiles
the current SQLAlchemy metadata, so fresh databases already carry the columns.

Revision ID: 0014_workflow_contract
Revises: 0013_scim_groups
Create Date: 2026-11-24
"""

from __future__ import annotations

from alembic import op

revision = "0014_workflow_contract"
down_revision = "0013_scim_groups"
branch_labels = None
depends_on = None

_TASK_COLUMNS = (
    ("clearance", "TEXT NOT NULL DEFAULT 'L2'"),
    ("reviewer_uid", "TEXT"),
    ("batch_id", "TEXT"),
    ("batch_index", "INTEGER NOT NULL DEFAULT 0"),
    ("batch_size", "INTEGER NOT NULL DEFAULT 1"),
    ("parent_task_id", "TEXT"),
)

_TASK_CHECKS = {
    "ck_tasks_clearance": "clearance IN ('L1','L2','L3','L4')",
    "ck_tasks_batch_index": "batch_index >= 0",
    "ck_tasks_batch_size": "batch_size >= 1",
    "ck_tasks_batch_bounds": "batch_index < batch_size",
}


def _add_columns(table: str, columns: tuple[tuple[str, str], ...]) -> None:
    for name, ddl in columns:
        op.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {ddl}")


def _add_checks(table: str, checks: dict[str, str]) -> None:
    for name, expression in checks.items():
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
    _add_columns("tasks", _TASK_COLUMNS)
    _add_checks("tasks", _TASK_CHECKS)
    # Existing L3/L4 rows predate the workflow floor column (default 'L2');
    # backfill from the ABAC data level so an upgrade never downgrades them.
    op.execute(
        "UPDATE tasks SET clearance = data_level "
        "WHERE data_level IN ('L3','L4') AND clearance = 'L2'"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_batch "
        "ON tasks (batch_id, batch_index) WHERE batch_id IS NOT NULL"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_reviewer "
        "ON tasks (reviewer_uid) WHERE reviewer_uid IS NOT NULL"
    )


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS idx_tasks_reviewer")
    op.execute("DROP INDEX IF EXISTS idx_tasks_batch")
    for name in _TASK_CHECKS:
        op.execute(f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {name}")
    for name, _ in reversed(_TASK_COLUMNS):
        op.execute(f"ALTER TABLE tasks DROP COLUMN IF EXISTS {name}")