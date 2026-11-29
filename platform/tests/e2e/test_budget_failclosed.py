"""E3 acceptance: a budget backend outage rejects 100% of requests (no upstream)."""

from __future__ import annotations

import asyncio
import time

import httpx
import jwt
import pytest

from services.modelgateway.main import create_app
from services.modelgateway.schemas import EndpointConfig, EndpointSet
from tidal.adapters.memory import MemoryUsageRepo

SECRET = "e2e-budget-secret"
AUDIENCE = "model-gateway"

BODY = {
    "id": "chatcmpl-e2e",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def token() -> str:
    now = int(time.time())
    return jwt.encode(
        {
            "sub": "u-1",
            "tidal:tenant": "tenant-1",
            "tidal:task": "task-1",
            "tidal:token_budget": 100,
            "tidal:role": "employee",
            "aud": AUDIENCE,
            "exp": now + 300,
            "iat": now,
        },
        SECRET,
        algorithm="HS256",
    )


class ToggleRedis:
    def __init__(self) -> None:
        self.healthy = False
        self.gets = 0

    def register_script(self, script):  # noqa: ANN001, ARG002
        async def _call(*args, **kwargs):  # noqa: ANN002, ANN003
            if not self.healthy:
                raise ConnectionError("redis down")
            return [1, 1, 0]

        return _call

    async def get(self, key):  # noqa: ARG002
        self.gets += 1
        if not self.healthy:
            raise ConnectionError("redis down")
        return None

    async def set(self, *args, **kwargs):  # noqa: ANN002, ANN003
        if not self.healthy:
            raise ConnectionError("redis down")
        return True

    async def incrby(self, key, amount):  # noqa: ARG002
        if not self.healthy:
            raise ConnectionError("redis down")
        return amount

    async def expire(self, key, ttl):  # noqa: ARG002
        return True

    async def time(self):
        return (1_700_000_000, 0)


@pytest.mark.asyncio
async def test_outage_rejects_then_half_open_recovers():
    from services.modelgateway.config import ModelGatewaySettings

    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=BODY)

    redis = ToggleRedis()
    settings = ModelGatewaySettings(
        dev_auth_secret=SECRET,
        mock=False,
        ratelimit_fail_open=True,
        budget_breaker_failures=2,
        budget_breaker_open_s=0.01,
        daily_token_quota=1_000_000,
    )
    endpoints = EndpointSet(
        endpoints=(
            EndpointConfig(
                name="ep-a",
                base_url="https://ep-a.example.com/v1",
                models=("m1",),
            ),
        )
    )
    app = create_app(
        settings,
        endpoint_set=endpoints,
        usage_repo=MemoryUsageRepo(),
        redis=redis,
        transport=httpx.MockTransport(handler),
    )
    headers = {"Authorization": f"Bearer {token()}"}
    payload = {"model": "m1", "messages": [{"role": "user", "content": "hi"}]}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    ) as client:
        first = await client.post("/v1/chat/completions", json=payload, headers=headers)
        second = await client.post("/v1/chat/completions", json=payload, headers=headers)
        assert first.status_code == 503
        assert second.status_code == 503
        assert first.json()["error"]["code"] == "budget_unavailable"
        assert calls == 0

        # Cooldown elapsed -> one half-open probe; a healthy backend recovers.
        await asyncio.sleep(0.02)
        redis.healthy = True
        recovered = await client.post(
            "/v1/chat/completions", json=payload, headers=headers
        )
    assert recovered.status_code == 200
    assert calls == 1

@pytest.mark.asyncio
async def test_streaming_request_fails_closed_before_upstream():
    from services.modelgateway.config import ModelGatewaySettings

    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=BODY)

    redis = ToggleRedis()  # healthy=False: budget backend is down
    settings = ModelGatewaySettings(
        dev_auth_secret=SECRET,
        mock=False,
        ratelimit_fail_open=True,
        budget_breaker_failures=10,
        budget_breaker_open_s=60.0,
        daily_token_quota=1_000_000,
    )
    endpoints = EndpointSet(
        endpoints=(
            EndpointConfig(
                name="ep-a",
                base_url="https://ep-a.example.com/v1",
                models=("m1",),
            ),
        )
    )
    app = create_app(
        settings,
        endpoint_set=endpoints,
        usage_repo=MemoryUsageRepo(),
        redis=redis,
        transport=httpx.MockTransport(handler),
    )
    headers = {"Authorization": f"Bearer {token()}"}
    payload = {
        "model": "m1",
        "messages": [{"role": "user", "content": "hi"}],
        "stream": True,
    }
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    ) as client:
        response = await client.post(
            "/v1/chat/completions", json=payload, headers=headers
        )
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "budget_unavailable"
    assert calls == 0
