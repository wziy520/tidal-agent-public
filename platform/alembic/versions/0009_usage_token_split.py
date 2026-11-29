"""Split usage tokens into input/output for accurate chargeback.

Additive columns on ``usage_records``.  Legacy rows only stored the total;
they are backfilled as input tokens so existing daily totals and settlements
remain stable until new metering data arrives.

The bootstrap migration (0001) compiles the *current* SQLAlchemy metadata, so
fresh databases already have these columns.  The ``IF NOT EXISTS`` DDL below
keeps this migration valid for both fresh installs and already-deployed
databases, and it renders correctly with ``alembic upgrade head --sql``.

Revision ID: 0009_usage_token_split
Revises: 0008_worm_approvals
Create Date: 2026-11-22
"""

from __future__ import annotations

from alembic import op

revision = "0009_usage_token_split"
down_revision = "0008_worm_approvals"
branch_labels = None
depends_on = None

TABLE = "usage_records"

_ADD_CONSTRAINTS = """
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'ck_usage_tokens_in'
    ) THEN
        ALTER TABLE usage_records
            ADD CONSTRAINT ck_usage_tokens_in CHECK (tokens_in >= 0);
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'ck_usage_tokens_out'
    ) THEN
        ALTER TABLE usage_records
            ADD CONSTRAINT ck_usage_tokens_out CHECK (tokens_out >= 0);
    END IF;
END $$;
"""


def upgrade() -> None:
    op.execute(
        "ALTER TABLE usage_records "
        "ADD COLUMN IF NOT EXISTS tokens_in BIGINT NOT NULL DEFAULT 0"
    )
    op.execute(
        "ALTER TABLE usage_records "
        "ADD COLUMN IF NOT EXISTS tokens_out BIGINT NOT NULL DEFAULT 0"
    )
    op.execute(_ADD_CONSTRAINTS)
    # Backfill legacy total-only rows (no split recorded before this revision).
    op.execute(
        "UPDATE usage_records SET tokens_in = tokens "
        "WHERE tokens_in = 0 AND tokens_out = 0 AND tokens > 0"
    )


def downgrade() -> None:
    op.execute(
        "ALTER TABLE usage_records DROP CONSTRAINT IF EXISTS ck_usage_tokens_out"
    )
    op.execute(
        "ALTER TABLE usage_records DROP CONSTRAINT IF EXISTS ck_usage_tokens_in"
    )
    op.execute("ALTER TABLE usage_records DROP COLUMN IF EXISTS tokens_out")
    op.execute("ALTER TABLE usage_records DROP COLUMN IF EXISTS tokens_in")