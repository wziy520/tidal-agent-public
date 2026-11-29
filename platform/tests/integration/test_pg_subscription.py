"""Real PostgreSQL round-trip for periodic subscription storage.

The table is owned by Alembic revision ``0015_subscriptions``; the store's
idempotent ``ensure_schema`` keeps isolated test databases usable without a
migration run.  The fixture only deletes its tenant rows so it never removes a
migrated table shared with the rest of the suite.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from tidal.adapters.pg import create_session_factory
from tidal.adapters.subscription import PgSubscriptionStore, SubscriptionRecord

DSN = os.environ.get("TIDAL_TEST_PG_DSN")
TENANT = "it-subscription"
NOW = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not DSN, reason="TIDAL_TEST_PG_DSN is not configured"),
]


def _record(**overrides) -> SubscriptionRecord:
    values = {
        "id": "sub-integration-1",
        "tenant_id": TENANT,
        "owner_uid": "u-it",
        "workflow_id": "US-246",
        "title": "Weekly operating report",
        "task_type": "data",
        "cron": "0 5 * * 1",
        "timezone": "Asia/Shanghai",
        "params": {"input_uris": ["s3://tidal-artifacts/it/in.csv"]},
        "enabled": True,
        "next_run_at": NOW + timedelta(hours=1),
        "last_run_at": None,
        "last_task_id": None,
        "last_error": None,
        "run_count": 0,
        "failure_count": 0,
        "created_at": NOW,
        "updated_at": NOW,
    }
    values.update(overrides)
    return SubscriptionRecord(**values)


async def _clear_tenant(factory) -> None:  # noqa: ANN001
    async with factory() as session:
        await session.execute(
            sa.text("DELETE FROM subscriptions WHERE tenant_id = :tenant"),
            {"tenant": TENANT},
        )
        await session.commit()


@pytest.fixture
async def sessions():
    engine = create_async_engine(DSN or "")
    factory = create_session_factory(engine)
    await PgSubscriptionStore(factory).ensure_schema()
    await _clear_tenant(factory)
    try:
        yield factory
    finally:
        await _clear_tenant(factory)
        await engine.dispose()


async def test_pg_subscription_crud_due_and_claim(sessions) -> None:
    store = PgSubscriptionStore(sessions)
    record = _record()
    await store.save(record)
    loaded = await store.get(record.id)
    assert loaded is not None
    assert loaded.params == record.params
    assert loaded.next_run_at == record.next_run_at
    assert [item.id for item in await store.list_for_owner(TENANT, "u-it")] == [
        record.id
    ]
    assert await store.list_for_owner(TENANT, "other") == []
    assert [item.id for item in await store.list_due(NOW + timedelta(hours=2))] == [
        record.id
    ]
    missing = await store.claim(
        record.id,
        expected_next_run_at=NOW,
        now=NOW,
        next_run_at=NOW + timedelta(days=7),
    )
    assert missing is None
    claimed = await store.claim(
        record.id,
        expected_next_run_at=record.next_run_at,
        now=NOW + timedelta(hours=2),
        next_run_at=NOW + timedelta(days=7),
    )
    assert claimed is not None
    assert claimed.run_count == 1
    assert claimed.last_run_at == NOW + timedelta(hours=2)
    assert await store.list_due(NOW + timedelta(days=1)) == []
    assert await store.delete(record.id) is True
    assert await store.delete(record.id) is False
    assert await store.get(record.id) is None


async def test_pg_subscription_schema_and_disabled_filter(sessions) -> None:
    store = PgSubscriptionStore(sessions)
    await store.ensure_schema()
    async with sessions() as session:
        exists = await session.scalar(
            sa.text("SELECT to_regclass('subscriptions') IS NOT NULL")
        )
    assert exists is True
    disabled = _record(id="sub-disabled", enabled=False, next_run_at=None)
    await store.save(disabled)
    assert await store.list_due(NOW + timedelta(days=30)) == []