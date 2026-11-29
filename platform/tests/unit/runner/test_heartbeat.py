"""T08-08: heartbeat endpoint auth, Redis TTL, metadata and drain flag."""

from __future__ import annotations

from datetime import timedelta

import httpx
import pytest
from httpx import ASGITransport

from services.runner.app import RunnerServices, create_app
from services.runner.auth import TokenValidator
from services.runner.heartbeat import HeartbeatService
from services.runner.models import HeartbeatIn, RunMetadata
from services.runner.repositories import MemoryRunMetadataRepo
from tests.unit.runner.conftest import FIXED_NOW, TASK_ID
from tidal.errors import AuthError, ForbiddenError


def _hb(**overrides) -> HeartbeatIn:
    data = {
        "task_id": TASK_ID,
        "step": 3,
        "checkpoint_step": 2,
        "state": "running",
        "tokens_used": 120,
        "cpu_seconds": 4.5,
        "ts": FIXED_NOW,
    }
    data.update(overrides)
    return HeartbeatIn(**data)


def _validator() -> TokenValidator:
    return TokenValidator(
        secret="unit-test-secret-" + "x" * 16,
        audience="tidal-platform",
        clock=lambda: FIXED_NOW,
    )


# --- token validation ----------------------------------------------------


def test_valid_token_roundtrip() -> None:
    validator = _validator()
    token = validator.issue(sub=TASK_ID, tenant="10086", ttl_s=3600)
    claims = validator.validate(token, task_id=TASK_ID, tenant_id="10086")
    assert claims.sub == TASK_ID
    assert claims.tenant == "10086"


def test_missing_token_rejected() -> None:
    with pytest.raises(AuthError):
        _validator().validate("")


def test_wrong_subject_forbidden() -> None:
    validator = _validator()
    token = validator.issue(sub="other", tenant="10086")
    with pytest.raises(ForbiddenError):
        validator.validate(token, task_id=TASK_ID)


def test_cross_tenant_forbidden() -> None:
    validator = _validator()
    token = validator.issue(sub=TASK_ID, tenant="9999")
    with pytest.raises(ForbiddenError):
        validator.validate(token, task_id=TASK_ID, tenant_id="10086")


def test_expired_token_rejected() -> None:
    validator = _validator()
    token = validator.issue(sub=TASK_ID, tenant="10086", ttl_s=-10)
    with pytest.raises(AuthError):
        validator.validate(token)


# --- service -------------------------------------------------------------


def _service(redis, meta_repo, clock=None):
    return HeartbeatService(
        redis=redis,
        repo=meta_repo,
        clock=clock or (lambda: FIXED_NOW),
        ttl_s=90,
        write_interval_s=30,
    )


async def test_heartbeat_ttl_and_metadata(redis) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(task_id=TASK_ID, tenant_id="10086", updated_at=FIXED_NOW)
    )
    service = _service(redis, repo)
    out = await service.record(_hb(), tenant_id="10086")
    assert out.drain is False
    assert redis.ttls[f"hb:{TASK_ID}"] == 90
    meta = await repo.get(TASK_ID)
    assert meta.last_step == 3
    assert meta.tokens_used == 120
    assert meta.last_heartbeat_at == FIXED_NOW

    later = _hb(ts=FIXED_NOW + timedelta(seconds=10), step=4)
    await service.record(later, tenant_id="10086")
    meta = await repo.get(TASK_ID)
    assert meta.last_step == 3, "metadata writes are throttled to 30s"
    assert repo.heartbeat_writes == 1


async def test_heartbeat_returns_drain(redis) -> None:
    from datetime import timedelta as td

    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(
            task_id=TASK_ID,
            tenant_id="10086",
            drain_reason="window_closing",
            drain_deadline_at=FIXED_NOW + td(seconds=60),
            updated_at=FIXED_NOW,
        )
    )
    await redis.setex(f"draining:{TASK_ID}", 120, "window_closing")
    out = await _service(redis, repo).record(_hb(), tenant_id="10086")
    assert out.drain is True
    assert out.grace_remaining_s == 60


async def test_heartbeat_cross_tenant_forbidden(redis) -> None:
    repo = MemoryRunMetadataRepo()
    await repo.save(
        RunMetadata(task_id=TASK_ID, tenant_id="10086", updated_at=FIXED_NOW)
    )
    with pytest.raises(ForbiddenError):
        await _service(redis, repo).record(_hb(), tenant_id="9999")


async def test_heartbeat_unknown_task_not_leaked(redis) -> None:
    out = await _service(redis, MemoryRunMetadataRepo()).record(
        _hb(), tenant_id="10086"
    )
    assert out.drain is False
    assert f"hb:{TASK_ID}" in redis.values


# --- FastAPI endpoints ---------------------------------------------------


def _app(redis):
    repo = MemoryRunMetadataRepo()
    validator = _validator()
    service = HeartbeatService(
        redis=redis, repo=repo, clock=lambda: FIXED_NOW, ttl_s=90
    )
    return (
        create_app(RunnerServices(heartbeat=service, token_validator=validator)),
        validator,
        repo,
    )


async def test_health_endpoints_and_metrics() -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=create_app(RunnerServices())),
        base_url="http://test",
    ) as client:
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        ready = await client.get("/readyz")
        assert ready.status_code == 200
        metrics = await client.get("/metrics")
        assert metrics.status_code == 200
        assert "# HELP" in metrics.text


async def test_heartbeat_requires_task_token(redis) -> None:
    app, _validator_, _repo = _app(redis)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post("/internal/v1/heartbeat", json=_hb().model_dump(mode="json"))
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "auth_error"


async def test_heartbeat_endpoint_accepts_valid_token(redis) -> None:
    app, validator, _repo = _app(redis)
    token = validator.issue(sub=TASK_ID, tenant="10086")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/internal/v1/heartbeat",
            json=_hb().model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 200
    assert response.json()["drain"] is False


async def test_heartbeat_endpoint_cross_tenant_403(redis) -> None:
    app, validator, repo = _app(redis)
    await repo.save(
        RunMetadata(task_id=TASK_ID, tenant_id="10086", updated_at=FIXED_NOW)
    )
    token = validator.issue(sub=TASK_ID, tenant="9999")
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/internal/v1/heartbeat",
            json=_hb().model_dump(mode="json"),
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 403