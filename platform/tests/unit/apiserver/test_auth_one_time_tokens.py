"""Refresh tokens and OAuth state are single-use even under concurrency."""

from __future__ import annotations

import asyncio

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.session import consume_cached_entry
from services.apiserver.repository.memory import MemoryCache, memory_bundle
from tests.unit.apiserver.conftest import make_settings


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def test_memory_cache_honours_ttl():
    now = [0.0]
    cache = MemoryCache(time_fn=lambda: now[0])
    await cache.set_json("session", {"uid": "u1"}, ttl_s=60)
    assert await cache.get_json("session") == {"uid": "u1"}
    now[0] = 61.0
    assert await cache.get_json("session") is None

    await cache.set_json("once", {"uid": "u1"}, ttl_s=60)
    now[0] = 122.0
    assert await cache.consume_json("once") is None


async def test_rate_window_resets_after_ttl():
    now = [0.0]
    cache = MemoryCache(time_fn=lambda: now[0])
    assert await cache.incr_window("rl", ttl_s=10) == 1
    assert await cache.incr_window("rl", ttl_s=10) == 2
    now[0] = 11.0
    assert await cache.incr_window("rl", ttl_s=10) == 1


async def test_consume_is_atomic(clock):
    cache = MemoryCache()
    await cache.set_json("once", {"value": 1}, ttl_s=60)
    first, second = await asyncio.gather(
        consume_cached_entry(cache, "once"),
        consume_cached_entry(cache, "once"),
    )
    assert sorted([first is not None, second is not None]) == [False, True]
    assert await cache.get_json("once") is None


async def test_concurrent_refresh_rotates_exactly_once(clock):
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    async with _client(app) as client:
        login = await client.post("/api/v1/auth/dev-login", json={"uid": "racer"})
        assert login.status_code == 200, login.text
        refresh_token = login.json()["data"]["refresh_token"]

        responses = await asyncio.gather(
            *[
                client.post(
                    "/api/v1/auth/refresh", json={"refresh_token": refresh_token}
                )
                for _ in range(2)
            ]
        )

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [200, 401]
    rejected = next(r for r in responses if r.status_code == 401)
    assert rejected.json()["error"]["code"] == "TOKEN_INVALID"
    rotated = next(r for r in responses if r.status_code == 200)
    assert rotated.json()["data"]["access_token"]
    assert rotated.json()["data"]["refresh_token"] != refresh_token