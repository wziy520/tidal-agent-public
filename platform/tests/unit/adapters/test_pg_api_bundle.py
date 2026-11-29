"""Production API RepoBundle: real PG/Redis stores, no memory fallback."""

from __future__ import annotations

from datetime import UTC, datetime

import fakeredis.aioredis
import pytest

from services.apiserver.repository.protocols import IdempotencyRecord, OutboxEvent
from services.apiserver.settings import APISettings
from services.wiring.production import build_pg_api_bundle
from tidal.adapters.pg_api import PgDistributionRepo, PgNotificationPreferenceRepo
from tidal.adapters.redisx import (
    PgRedisReadiness,
    RedisCache,
    RedisIdempotencyRepo,
    RedisOutboxRepo,
    RedisTemplateRepo,
    RedisTenantMetaRepo,
)
from tidal.distribution import NotificationPreference
from tidal.errors import Conflict, ValidationError


def _bundle(redis):
    return build_pg_api_bundle(
        APISettings(),
        session_factory=lambda: None,
        redis=redis,
        clock=lambda: datetime(2026, 11, 23, 12, 0, tzinfo=UTC),
    )


def test_bundle_requires_pg_and_redis() -> None:
    with pytest.raises(ValidationError):
        build_pg_api_bundle(APISettings(), session_factory=None, redis=object())
    with pytest.raises(ValidationError):
        build_pg_api_bundle(APISettings(), session_factory=object(), redis=None)


async def test_bundle_uses_real_stores_and_redis_state_is_shared() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    bundle = _bundle(redis)
    assert isinstance(bundle.distributions, PgDistributionRepo)
    assert isinstance(bundle.notification_prefs, PgNotificationPreferenceRepo)
    assert isinstance(bundle.templates, RedisTemplateRepo)
    assert isinstance(bundle.cache, RedisCache)
    assert isinstance(bundle.idempotency, RedisIdempotencyRepo)
    assert isinstance(bundle.outbox, RedisOutboxRepo)
    assert isinstance(bundle.tenant_meta, RedisTenantMetaRepo)
    assert isinstance(bundle.readiness, PgRedisReadiness)
    assert type(bundle.tasks).__name__ == "PgTaskRepo"
    assert type(bundle.queue).__name__ == "PgQueueRepo"
    assert type(bundle.settlements).__name__ == "PgSettlementRepo"

    now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)
    # Direct repository roundtrip is covered by the PG integration test;
    # here we prove the bundle is not memory-backed and Redis state is shared.
    second = _bundle(redis)
    await bundle.cache.set_json("status", {"state": "ok"}, ttl_s=60)
    assert await second.cache.get_json("status") == {"state": "ok"}
    await bundle.tenant_meta.set_status("t1", "active")
    assert await second.tenant_meta.get_status("t1") == "active"

    idem = IdempotencyRecord(
        tenant_id="t1",
        key="k1",
        fingerprint="f" * 64,
        task_id="t1",
        created_at=now,
    )
    await bundle.idempotency.put(idem)
    stored = await second.idempotency.get("t1", "k1")
    assert stored is not None and stored.task_id == "t1"
    with pytest.raises(Conflict):
        await second.idempotency.put(idem)
    async with second.idempotency.lock("t1", "k1"):
        pass

    await bundle.outbox.append(
        OutboxEvent(topic="task.created", tenant_id="t1", payload={"x": 1}, created_at=now)
    )
    entries = await second.outbox.entries()
    assert entries[0].topic == "task.created"

    preference = NotificationPreference(uid="u1", channels=["inapp"])
    assert preference.uid == "u1"
    health = await bundle.readiness.check()
    assert health == {"postgres": False, "redis": True}
    await redis.aclose()


async def test_bundle_transaction_and_readiness_with_working_session() -> None:
    class Transaction:
        entered = False

        async def __aenter__(self):
            Transaction.entered = True

        async def __aexit__(self, exc_type, exc, tb):  # noqa: ANN001
            return False

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):  # noqa: ANN001
            return False

        def begin(self):
            return Transaction()

        async def execute(self, statement):  # noqa: ANN001, ARG002
            return None

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    bundle = build_pg_api_bundle(
        APISettings(), session_factory=lambda: Session(), redis=redis
    )
    async with bundle.transaction():
        pass
    assert Transaction.entered is True
    assert await bundle.readiness.check() == {"postgres": True, "redis": True}
    await redis.aclose()


async def test_redis_template_store_roundtrips_record() -> None:
    from services.apiserver.seed_templates import SEED_TEMPLATES
    from services.apiserver.template_support import _record_from_seed

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    store = RedisTemplateRepo(redis)
    record = _record_from_seed(SEED_TEMPLATES[0], datetime.now(UTC))
    await store.save(record)
    assert (await store.get(record.id)).name == record.name
    assert [item.id for item in await store.list_all()] == [record.id]
    await redis.aclose()