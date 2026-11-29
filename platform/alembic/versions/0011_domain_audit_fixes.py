"""Domain-audit persistence fixes (P0-1/P0-2/P0-3/P1-5/P2-18/P3-3).

* ``tasks``: persist the Spec-10 ABAC attributes (org_unit_id, project_id,
  data_level, zone) so quota/scheduling/egress never read defaults after a
  round-trip.
* ``tenants``: persist the governance binding and additive quotas, and allow
  the ``org_unit`` kind the API already accepts.
* ``credential_lease``: separate ``expired_at`` from ``revoked_at``.
* ``task_events``: add the catch-all DEFAULT partition for out-of-window ts.

The bootstrap migration (0001) compiles the *current* SQLAlchemy metadata, so
fresh databases already have the new columns/constraints.  Every statement is
``IF [NOT] EXISTS``-guarded to stay valid for both fresh installs and
already-deployed databases.

Revision ID: 0011_domain_audit_fixes
Revises: 0010_scheduling_policy
Create Date: 2026-11-23
"""

from __future__ import annotations

from alembic import op

revision = "0011_domain_audit_fixes"
down_revision = "0010_scheduling_policy"
branch_labels = None
depends_on = None

_TENANT_COLUMNS = (
    ("org_unit_id", "TEXT"),
    ("bu", "TEXT"),
    ("data_domain", "TEXT"),
    ("sovereignty_profile", "TEXT"),
    ("storage_gb", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
    ("mcp_calls_per_day", "INTEGER NOT NULL DEFAULT 0"),
    ("egress_gb", "DOUBLE PRECISION NOT NULL DEFAULT 0"),
)

_TASK_COLUMNS = (
    ("org_unit_id", "TEXT"),
    ("project_id", "TEXT"),
    ("data_level", "TEXT NOT NULL DEFAULT 'L2'"),
    ("zone", "TEXT"),
)

_TENANT_CHECKS = {
    "ck_tenants_storage_gb": "storage_gb >= 0",
    "ck_tenants_mcp_calls": "mcp_calls_per_day >= 0",
    "ck_tenants_egress_gb": "egress_gb >= 0",
}

_TASK_CHECKS = {
    "ck_tasks_data_level": "data_level IN ('L1','L2','L3','L4')",
    "ck_tasks_zone": "zone IS NULL OR zone IN ('Z0','Z1','Z2','Z3','Z4')",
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
    _add_columns("tenants", _TENANT_COLUMNS)
    op.execute("ALTER TABLE tenants DROP CONSTRAINT IF EXISTS ck_tenants_kind")
    op.execute(
        "ALTER TABLE tenants ADD CONSTRAINT ck_tenants_kind "
        "CHECK (kind IN ('employee', 'team', 'org_unit'))"
    )
    _add_checks("tenants", _TENANT_CHECKS)

    _add_columns("tasks", _TASK_COLUMNS)
    _add_checks("tasks", _TASK_CHECKS)
    op.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_org_unit_state "
        "ON tasks (org_unit_id, state) WHERE org_unit_id IS NOT NULL"
    )

    op.execute(
        "ALTER TABLE credential_lease "
        "ADD COLUMN IF NOT EXISTS expired_at TIMESTAMP WITH TIME ZONE"
    )
    op.execute(
        "CREATE TABLE IF NOT EXISTS task_events_default "
        "PARTITION OF task_events DEFAULT"
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS task_events_default")
    op.execute("ALTER TABLE credential_lease DROP COLUMN IF EXISTS expired_at")
    op.execute("DROP INDEX IF EXISTS idx_tasks_org_unit_state")
    for name in _TASK_CHECKS:
        op.execute(f"ALTER TABLE tasks DROP CONSTRAINT IF EXISTS {name}")
    for name, _ in reversed(_TASK_COLUMNS):
        op.execute(f"ALTER TABLE tasks DROP COLUMN IF EXISTS {name}")
    for name in _TENANT_CHECKS:
        op.execute(f"ALTER TABLE tenants DROP CONSTRAINT IF EXISTS {name}")
    op.execute("ALTER TABLE tenants DROP CONSTRAINT IF EXISTS ck_tenants_kind")
    op.execute(
        "ALTER TABLE tenants ADD CONSTRAINT ck_tenants_kind "
        "CHECK (kind IN ('employee', 'team'))"
    )
    for name, _ in reversed(_TENANT_COLUMNS):
        op.execute(f"ALTER TABLE tenants DROP COLUMN IF EXISTS {name}")