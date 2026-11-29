"""Real PostgreSQL: usage token split round-trip and legacy fallback."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tidal.adapters.pg import create_session_factory
from tidal.adapters.pg_aux import PgUsageRepo
from tidal.models import UsageRecord

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
TENANT = "it-usage-split"

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DSN, reason="TIDAL_TEST_PG_DSN is not configured"),
]


def _migrate() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(PLATFORM / "alembic.ini"),
            "upgrade",
            "heads",
        ],
        cwd=PLATFORM,
        env={**os.environ, "TIDAL_TEST_PG_DSN": DSN or ""},
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


@pytest.fixture(scope="module", autouse=True)
def migrated() -> None:
    _migrate()


@pytest.fixture
async def sessions():
    engine = create_async_engine(DSN or "")
    try:
        factory = create_session_factory(engine)
        async with factory() as session:
            await session.execute(
                sa.text("DELETE FROM usage_records WHERE tenant_id = :tenant"),
                {"tenant": TENANT},
            )
            await session.commit()
        yield factory
    finally:
        async with create_session_factory(engine)() as session:
            await session.execute(
                sa.text("DELETE FROM usage_records WHERE tenant_id = :tenant"),
                {"tenant": TENANT},
            )
            await session.commit()
        await engine.dispose()


@pytest.mark.asyncio
async def test_pg_usage_split_and_legacy_fallback(sessions):
    repo = PgUsageRepo(sessions)
    await repo.record(
        UsageRecord(
            tenant_id=TENANT,
            task_id="split-knows",
            ts=NOW,
            tokens=15,
            tokens_in=10,
            tokens_out=5,
            cpu_seconds=1.5,
        )
    )
    # Legacy writer predating the split: total only, split columns stay 0.
    async with sessions() as session:
        await session.execute(
            sa.text(
                "INSERT INTO usage_records "
                "(tenant_id, task_id, ts, tokens, tokens_in, tokens_out, cpu_seconds) "
                "VALUES (:tenant, 'legacy', :ts, 7, 0, 0, 0.5)"
            ),
            {"tenant": TENANT, "ts": NOW},
        )
        await session.commit()

    totals = await repo.daily_totals(TENANT, NOW.date())
    assert totals.tokens == 22
    assert totals.tokens_in == 17  # 10 split + 7 legacy attributed to input
    assert totals.tokens_out == 5
    assert totals.cpu_seconds == pytest.approx(2.0)