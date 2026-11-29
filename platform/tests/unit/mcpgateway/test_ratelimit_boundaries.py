"""Token-bucket configuration and validation boundaries."""

from __future__ import annotations

import pytest

from services.mcpgateway.ratelimit import (
    McpRateLimiter,
    RateLimitUnavailable,
    RedisTokenBucket,
)
from tidal.errors import ValidationError


class NullRedis:
    def register_script(self, script):  # noqa: ANN001, ARG002
        return None


class RaisingRedis:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    def register_script(self, script):  # noqa: ANN001, ARG002
        async def _call(**_kwargs):
            raise self._exc

        return _call

    async def time(self):
        return (1000, 0)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"capacity": 0, "refill_per_s": 1.0},
        {"capacity": 1, "refill_per_s": 0.0},
        {"capacity": -1, "refill_per_s": -1.0},
    ],
)
def test_bucket_requires_positive_capacity_and_refill(kwargs):
    with pytest.raises(ValidationError):
        RedisTokenBucket(NullRedis(), "mcp:rl:t", **kwargs)


def test_bucket_requires_non_empty_key():
    with pytest.raises(ValidationError):
        RedisTokenBucket(NullRedis(), "", capacity=1, refill_per_s=1.0)


@pytest.mark.asyncio
async def test_acquire_rejects_non_positive_cost(redis):
    bucket = RedisTokenBucket(redis, "mcp:rl:cost", capacity=2, refill_per_s=1.0)
    with pytest.raises(ValidationError):
        await bucket.acquire(cost=0)


@pytest.mark.asyncio
async def test_limiter_reraises_validation_errors_instead_of_degrading():
    limiter = McpRateLimiter(
        RaisingRedis(ValidationError("bad bucket")),
        rps=1,
        burst=1,
        server_rps=1,
        server_burst=1,
        discovery_rps=1,
        discovery_burst=1,
        fail_open=True,
    )
    with pytest.raises(ValidationError):
        await limiter.check_call("tenant-a", "github")


@pytest.mark.asyncio
async def test_fail_closed_discovery_outage_raises_unavailable():
    limiter = McpRateLimiter(
        RaisingRedis(ConnectionError("redis down")),
        rps=1,
        burst=1,
        server_rps=1,
        server_burst=1,
        discovery_rps=1,
        discovery_burst=1,
        fail_open=False,
    )
    with pytest.raises(RateLimitUnavailable):
        await limiter.check_discovery("tenant-a", "github")