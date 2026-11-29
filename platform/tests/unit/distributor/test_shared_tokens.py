"""Cross-process tvk/JIT registries and downstream service-token validation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import fakeredis.aioredis
import httpx
import jwt
import pytest

from services.distributor.app import create_app
from services.distributor.config import DistributorSettings
from services.distributor.jit import (
    DownstreamTokenValidator,
    RedisTokenRevocationList,
    build_shared_jit_registry,
)
from services.distributor.metrics import DistributorMetrics
from services.modelgateway.virtual_keys import RedisVirtualKeyRegistry
from tidal.errors import AuthError, ForbiddenError, TidalError

SECRET = "shared-registry-secret"
AUDIENCE = "tidal-platform"


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


def _token_factory():
    counter = {"n": 0}

    def factory() -> str:
        counter["n"] += 1
        return f"tvk_{counter['n']:032d}"

    return factory


async def test_virtual_keys_are_shared_and_transitively_revocable() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    clock = Clock()
    issuer = RedisVirtualKeyRegistry(
        redis, clock=clock, token_factory=_token_factory()
    )
    gateway = RedisVirtualKeyRegistry(redis, clock=clock)

    root = await issuer.issue_root(
        owner_uid="admin", allowed_models=frozenset({"m1", "m2"})
    )
    tenant = await issuer.issue_tenant(
        parent_token=root.token,
        tenant_id="tenant-1",
        owner_uid="admin",
        allowed_models=frozenset({"m1"}),
        ttl_s=3600,
    )
    task = await issuer.issue_task(
        parent_token=tenant.token,
        task_id="task-1",
        owner_uid="u-1",
        ttl_s=600,
    )

    # A different process (gateway) resolves the same tokens and parent chain.
    resolved = await gateway.resolve_active(task.token)
    assert resolved is not None and resolved.key_id == task.key.key_id
    assert (await gateway.resolve_active(root.token)).key_id == root.key.key_id

    # Revoking the root in the gateway replica invalidates issued task tokens.
    assert await gateway.revoke(root.key.key_id, actor="admin") == 3
    assert await issuer.resolve_active(task.token) is None
    assert await gateway.resolve_active(tenant.token) is None

    # Only the SHA-256 digest of the plaintext token is persisted.
    for key in await redis.keys("tidal:tvk:*"):
        if ":key:" not in str(key) and ":token:" not in str(key):
            continue
        value = await redis.get(key)
        if isinstance(value, bytes):
            value = value.decode()
        assert value is not None
        assert task.token not in value
        assert root.token not in value
    await redis.aclose()


async def test_virtual_key_registry_rejects_unknown_parent_tier() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    clock = Clock()
    registry = RedisVirtualKeyRegistry(
        redis, clock=clock, token_factory=_token_factory()
    )
    root = await registry.issue_root(owner_uid="admin")
    with pytest.raises(TidalError):
        await registry.issue_task(
            parent_token=root.token,
            task_id="t",
            owner_uid="u",
            ttl_s=60,
        )
    await redis.aclose()


async def test_shared_jit_registry_sees_another_replica_binding() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    first = build_shared_jit_registry(redis)
    second = build_shared_jit_registry(redis)
    from tidal.adapters.vault_crypto import JitTokenRecord

    record = JitTokenRecord(
        token="jit-token-1",
        task_id="task-1",
        owner_uid="u-1",
        credential_id="cred-1",
        expires_at=datetime.now(UTC) + timedelta(minutes=5),
        record_id="r-1",
    )
    await first.add(record)
    found = await second.by_task("task-1")
    assert [item.token for item in found] == ["jit-token-1"]
    await second.remove(record)
    assert await first.by_task("task-1") == []
    await redis.aclose()


async def test_downstream_validator_accepts_service_jwt_and_rejects_bad_tokens() -> None:
    clock = Clock()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    revoked = RedisTokenRevocationList(redis)
    validator = DownstreamTokenValidator(
        jwt_secret=SECRET,
        audience=AUDIENCE,
        revoked=revoked,
        clock=clock,
    )

    def token(**overrides):
        payload = {
            "sub": "svc-apiserver",
            "tidal:tenant": "platform",
            "tidal:role": "service",
            "aud": AUDIENCE,
            "exp": int(clock.now.timestamp()) + 60,
            "jti": "jti-1",
        }
        payload.update(overrides)
        return jwt.encode(payload, SECRET, algorithm="HS256")

    claims = await validator.validate(f"Bearer {token()}")
    assert claims.subject == "svc-apiserver"
    assert claims.role == "service"

    with pytest.raises(AuthError):
        await validator.validate(f"Bearer {token(exp=int(clock.now.timestamp()) - 1)}")
    with pytest.raises(AuthError):
        await validator.validate(f"Bearer {token(aud='other')}")
    with pytest.raises(ForbiddenError):
        await validator.validate(f"Bearer {token(**{'tidal:role': 'employee'})}")
    await revoked.revoke("jti-1")
    with pytest.raises(AuthError):
        await validator.validate(f"Bearer {token()}")
    with pytest.raises(AuthError):
        await validator.validate("Bearer not-a-jwt")
    with pytest.raises(AuthError):
        await validator.validate("")
    await redis.aclose()


async def test_distributor_routes_accept_jwt_and_honour_revocation(stack) -> None:
    clock = Clock()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    validator = DownstreamTokenValidator(
        jwt_secret=SECRET,
        audience=AUDIENCE,
        revoked=RedisTokenRevocationList(redis),
        clock=clock,
    )
    settings = DistributorSettings(service_token="")
    app = create_app(
        stack.service, settings, DistributorMetrics(), validator=validator
    )
    task = await stack.add_task(params={"distribution": [{"kind": "console"}]})

    def token(jti: str = "route-jti"):
        return jwt.encode(
            {
                "sub": "svc-apiserver",
                "tidal:tenant": "platform",
                "tidal:role": "service",
                "aud": AUDIENCE,
                "exp": int(clock.now.timestamp()) + 60,
                "jti": jti,
            },
            SECRET,
            algorithm="HS256",
        )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://distributor.test"
    ) as client:
        allowed = await client.post(
            f"/internal/v1/distribute/{task.id}",
            headers={"Authorization": f"Bearer {token()}"},
        )
        assert allowed.status_code == 200, allowed.text

        await RedisTokenRevocationList(redis).revoke("route-jti")
        denied = await client.post(
            f"/internal/v1/distribute/{task.id}",
            headers={"Authorization": f"Bearer {token()}"},
        )
        assert denied.status_code == 401
    await redis.aclose()