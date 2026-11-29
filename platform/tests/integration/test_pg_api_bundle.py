"""Real PG/Redis production API bundle (skipped without test services)."""

from __future__ import annotations

import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text

from services.apiserver.settings import APISettings
from services.wiring.production import build_pg_api_bundle
from tidal.adapters.pg import create_engine, create_session_factory
from tidal.distribution import DistributionRecord, DistributionTarget, NotificationPreference

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
REDIS_URL = os.environ.get("TIDAL_TEST_REDIS_URL")
PLATFORM = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        not DSN or not REDIS_URL,
        reason="TIDAL_TEST_PG_DSN / TIDAL_TEST_REDIS_URL are not configured",
    ),
]


def _migrate() -> None:
    env = {**os.environ, "TIDAL_PG_DSN": DSN or ""}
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
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr


async def test_production_bundle_roundtrips_pg_and_redis_state() -> None:
    from redis import asyncio as redis_asyncio

    _migrate()
    engine = create_engine(DSN or "")
    session_factory = create_session_factory(engine)
    redis = redis_asyncio.from_url(REDIS_URL or "", decode_responses=True)
    try:
        bundle = build_pg_api_bundle(
            APISettings(),
            session_factory=session_factory,
            redis=redis,
            clock=lambda: NOW,
        )
        record = DistributionRecord(
            id="bundle-dist-1",
            task_id="bundle-task-1",
            owner_uid="u-1",
            target=DistributionTarget(kind="console"),
            state="delivered",
            attempts=1,
            result_ref="console://ok",
            created_at=NOW,
            updated_at=NOW,
        )
        await bundle.distributions.save(record)
        loaded = await bundle.distributions.get(record.id)
        assert loaded is not None and loaded.state == "delivered"
        assert [item.id for item in await bundle.distributions.list_for_task("bundle-task-1")] == [
            record.id
        ]

        preference = NotificationPreference(
            uid="bundle-u1",
            channels=["inapp", "email"],
            events=["task.succeeded"],
            email="bundle@example.com",
        )
        await bundle.notification_prefs.save(preference)
        assert await bundle.notification_prefs.get("bundle-u1") == preference

        health = await bundle.readiness.check()
        assert health == {"postgres": True, "redis": True}

        # The Redis-backed idempotency store is shared by construction; a
        # separate bundle bound to the same Redis sees the same fingerprint.
        from services.apiserver.repository.protocols import IdempotencyRecord

        await bundle.idempotency.put(
            IdempotencyRecord(
                tenant_id="t-bundle",
                key="k-bundle",
                fingerprint="a" * 64,
                task_id="bundle-task-1",
                created_at=NOW,
            )
        )
        second = build_pg_api_bundle(
            APISettings(), session_factory=session_factory, redis=redis, clock=lambda: NOW
        )
        assert (await second.idempotency.get("t-bundle", "k-bundle")).task_id == "bundle-task-1"
    finally:
        async with session_factory() as session:
            await session.execute(
                text("DELETE FROM distribution_records WHERE id = 'bundle-dist-1'")
            )
            await session.execute(
                text("DELETE FROM notification_preferences WHERE uid = 'bundle-u1'")
            )
            await session.commit()
        await redis.delete("tidal:idem:t-bundle:k-bundle")
        await redis.aclose()
        await engine.dispose()