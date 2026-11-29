"""E3 virtual-key validation, rate-limit and catalog edges."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import fakeredis.aioredis
import pytest
from pydantic import ValidationError as PydanticValidationError

from services.modelgateway.ratelimit import RateLimitUnavailable
from services.modelgateway.virtual_keys import (
    KeyRateLimiter,
    ModelAdminService,
    VirtualKey,
    VirtualKeyRegistry,
    VirtualKeyTier,
)
from tidal.errors import ForbiddenError, NotFound, ValidationError

from .conftest import endpoint, endpoint_set

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


class BrokenRedis:
    def register_script(self, script):  # noqa: ANN001, ARG002
        async def _call(*args, **kwargs):  # noqa: ANN002, ANN003
            raise ConnectionError("down")

        return _call

    async def time(self):
        raise ConnectionError("down")


async def _root(registry, *, ttl=600):
    return await registry.issue_root(
        owner_uid="ops", ttl_s=ttl, allowed_models=frozenset({"m1", "m2"})
    )


async def _tenant(registry, root, *, ttl=300):
    return await registry.issue_tenant(
        parent_token=root.token,
        tenant_id="tenant-1",
        owner_uid="admin",
        allowed_models=frozenset({"m1"}),
        ttl_s=ttl,
        rpm=10,
    )


def test_virtual_key_direct_model_validation():
    with pytest.raises(PydanticValidationError):
        VirtualKey(
            key_id="k",
            tier=VirtualKeyTier.ROOT,
            tenant_id="tenant-1",
            owner_uid="ops",
            created_at=NOW,
            expires_at=NOW + timedelta(seconds=1),
        )
    with pytest.raises(PydanticValidationError):
        VirtualKey(
            key_id="k",
            tier=VirtualKeyTier.TENANT,
            tenant_id="tenant-1",
            owner_uid="admin",
            created_at=NOW,
            expires_at=NOW + timedelta(seconds=1),
        )
    with pytest.raises(PydanticValidationError):
        VirtualKey(
            key_id="k",
            tier=VirtualKeyTier.TASK,
            tenant_id="tenant-1",
            owner_uid="u-1",
            allowed_models=frozenset({"m1"}),
            created_at=NOW,
            expires_at=NOW + timedelta(seconds=1),
        )


async def test_registry_requires_live_parents_and_caps():
    clock = Clock()
    registry = VirtualKeyRegistry(clock=clock)
    with pytest.raises(ForbiddenError):
        await registry.issue_tenant(
            parent_token="bogus",
            tenant_id="t",
            owner_uid="a",
            allowed_models=frozenset({"m1"}),
            ttl_s=10,
        )

    short = await _root(registry, ttl=10)
    clock.now = NOW + timedelta(seconds=20)
    with pytest.raises(ForbiddenError):
        await registry.issue_tenant(
            parent_token=short.token,
            tenant_id="t",
            owner_uid="a",
            allowed_models=frozenset({"m1"}),
            ttl_s=10,
        )

    clock.now = NOW
    root = await _root(registry)
    tenant = await _tenant(registry, root)
    with pytest.raises(ValidationError):
        await registry.issue_task(
            parent_token=tenant.token,
            task_id="t",
            owner_uid="u-1",
            ttl_s=True,  # type: ignore[arg-type]
        )
    with pytest.raises(ValidationError):
        await registry.issue_task(
            parent_token=tenant.token,
            task_id="t",
            owner_uid="u-1",
            ttl_s=10,
            allowed_models=frozenset({"m2"}),
        )
    with pytest.raises(ValidationError):
        await registry.issue_task(
            parent_token=tenant.token,
            task_id="t",
            owner_uid="u-1",
            ttl_s=10,
            rpm=11,
        )
    with pytest.raises(NotFound):
        await registry.revoke("missing", actor="admin")

    task = await registry.issue_task(
        parent_token=tenant.token, task_id="t", owner_uid="u-1", ttl_s=10
    )
    assert task.key.allows_model("m1") is True
    assert task.key.allows_model("m2") is False
    await registry.revoke(tenant.key.key_id, actor="admin")
    assert registry.get(task.key.key_id).is_active(clock()) is False


async def test_key_rate_limiter_allows_burst_then_denies():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    try:
        limiter = KeyRateLimiter(redis, fail_open=True)
        assert (await limiter.check("key-1", 1)).allowed is True
        assert (await limiter.check("key-1", 1)).allowed is False
        with pytest.raises(ValidationError):
            await limiter.check("key-1", 0)
    finally:
        await redis.aclose()


async def test_key_rate_limiter_failure_policy():
    open_limiter = KeyRateLimiter(BrokenRedis(), fail_open=True)
    assert (await open_limiter.check("key-1", 1)).allowed is True
    closed_limiter = KeyRateLimiter(BrokenRedis(), fail_open=False)
    with pytest.raises(RateLimitUnavailable):
        await closed_limiter.check("key-1", 1)


async def test_model_admin_rejects_empty_or_unresolvable_aliases():
    admin = ModelAdminService(
        endpoint_set(endpoint("ep-a", models=["m1"])), clock=Clock()
    )
    with pytest.raises(ValidationError):
        await admin.update(actor_uid="a", roles={"platform-admin"}, model_aliases={})
    with pytest.raises(ValidationError):
        await admin.update(
            actor_uid="a", roles={"platform-admin"}, model_aliases={"": "m1"}
        )
    updated = await admin.update(
        actor_uid="a", roles={"platform-admin"}, model_aliases={"alias": "ep-a"}
    )
    assert updated.model_aliases == {"alias": "ep-a"}
    assert admin.catalog_version == 1