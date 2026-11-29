"""Initial schema compiled from the shared SQLAlchemy metadata.

The DDL is generated from ``Base.metadata`` at migration time so the domain
tables (``tidal/adapters/pg_schema.py``) and the service-local tables
(``services/wiring/pg_models.py``: MCP registry, run metadata) can never drift
from their models.  ``alembic upgrade head --sql`` renders the same statements
offline.

Revision ID: 0001_initial
Revises:
Create Date: 2026-11-22
"""

from __future__ import annotations

from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateSequence, CreateTable

from alembic import op
from services.wiring.pg_models import all_metadata
from tidal.adapters.pg_schema import TASK_EVENTS_ID_SEQ

revision = "0001_initial"
down_revision = None
branch_labels = None
depends_on = None

PARTITIONS_SQL = """
DO $$
DECLARE
    start_date date := date_trunc('month', now())::date;
    month_start date;
    month_end date;
BEGIN
    FOR i IN 0..3 LOOP
        month_start := start_date + (i || ' month')::interval;
        month_end := start_date + ((i + 1) || ' month')::interval;
        EXECUTE format(
            'CREATE TABLE IF NOT EXISTS task_events_%s PARTITION OF task_events '
            'FOR VALUES FROM (%L) TO (%L)',
            to_char(month_start, 'YYYY_MM'), month_start, month_end
        );
    END LOOP;
END $$;
"""


def _dialect():
    return postgresql.dialect()


def upgrade() -> None:
    dialect = _dialect()
    op.execute(str(CreateSequence(TASK_EVENTS_ID_SEQ).compile(dialect=dialect)))
    for table in all_metadata().sorted_tables:
        op.execute(str(CreateTable(table).compile(dialect=dialect)))
        for index in sorted(table.indexes, key=lambda item: item.name or ""):
            op.execute(str(CreateIndex(index).compile(dialect=dialect)))
    op.execute(PARTITIONS_SQL)


def downgrade() -> None:
    for table in reversed(all_metadata().sorted_tables):
        op.execute(f'DROP TABLE IF EXISTS "{table.name}" CASCADE')
    op.execute("DROP SEQUENCE IF EXISTS task_events_id_seq")