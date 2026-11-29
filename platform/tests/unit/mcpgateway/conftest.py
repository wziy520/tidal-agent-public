"""Fixtures for mcp-gateway unit tests (offline, no DNS/network)."""

from __future__ import annotations

import fakeredis.aioredis
import pytest

from .common import (  # noqa: F401 - re-exported for tests
    AUDIENCE,
    INTERNAL_GIT_IP,
    NOW,
    PUBLIC_IP,
    SECRET,
    TOOLS,
    FakeClock,
    RecordingMetrics,
    approval_token,
    default_handler,
    internal_resolver,
    make_token,
    principal,
    public_resolver,
)
from .harness import (  # noqa: F401 - re-exported for tests
    Harness,
    build_harness,
    harness_settings,
)


@pytest.fixture
def secret() -> str:
    return SECRET


@pytest.fixture
def token() -> str:
    return make_token()


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


@pytest.fixture
def metrics() -> RecordingMetrics:
    return RecordingMetrics()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def settings():
    return harness_settings()