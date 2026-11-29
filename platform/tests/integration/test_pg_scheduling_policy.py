"""Real PostgreSQL round-trip for the E7a policy/live stores (TIDAL_TEST_PG_DSN)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from services.scheduler.adapters.pg_policy import PgLiveStore, PgPolicyStore
from tidal.adapters.pg import create_session_factory
from tidal.errors import Conflict
from tidal.scheduling_policy import default_policy

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)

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
        env={**os.environ, "TIDAL_PG_DSN": DSN or ""},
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
        yield create_session_factory(engine)
    finally:
        await engine.dispose()


async def _reset(sessions) -> None:
    from sqlalchemy import text

    async with sessions() as session:
        await session.execute(text("DELETE FROM scheduling_policies WHERE id = 'default'"))
        await session.execute(text("DELETE FROM scheduling_live WHERE id = 'default'"))
        await session.commit()


async def test_policy_roundtrip_and_version_fence(sessions) -> None:
    await _reset(sessions)
    store = PgPolicyStore(sessions)
    # P2-10: no persisted override means the built-in policy is in force; the
    # store must never report "policy disabled".  The row version stays 0.
    initial = await store.load()
    assert initial is not None
    assert initial == default_policy()
    assert initial.version == 1
    assert await store.version() == 0

    first = default_policy(now=NOW, updated_by="admin")
    await store.save(first)
    loaded = await store.load()
    assert loaded is not None
    assert loaded.version == 1
    assert loaded.updated_by == "admin"
    assert loaded.priority_bands[0].name == "P0"
    assert loaded.volume.global_concurrency_cap == 10000

    second = first.apply_draft(
        first.to_draft(), actor="admin", now=NOW + timedelta(seconds=1)
    )
    await store.save(second)
    assert (await store.load()).version == 2  # type: ignore[union-attr]
    with pytest.raises(Conflict):
        await store.save(first)


async def test_live_snapshot_roundtrip(sessions) -> None:
    await _reset(sessions)
    store = PgLiveStore(sessions)
    assert await store.read() is None
    payload = {
        "running": 3,
        "admitted": 1,
        "queue_depth": 9,
        "per_tenant_running": {"t1": 3},
        "paused": {"global": False, "tenants": []},
        "policy_version": 2,
    }
    await store.write(payload)
    assert await store.read() == payload