"""Fixtures for model-gateway unit tests (offline only)."""

from __future__ import annotations

import time
from typing import Any

import fakeredis.aioredis
import jwt
import pytest

SECRET = "unit-test-secret"
AUDIENCE = "model-gateway"


def make_token(
    *,
    sub: str = "u-1",
    tenant: str = "tenant-1",
    role: str | None = "employee",
    scopes: list[str] | str | None = None,
    task: str | None = None,
    budget: int | None = None,
    models: list[str] | None = None,
    key_id: str | None = None,
    budget_scope: str | None = None,
    rpm: int | None = None,
    tpm: int | None = None,
    model_budgets: dict[str, int] | None = None,
    audience: str = AUDIENCE,
    expires_in: int = 300,
    secret: str = SECRET,
    algorithm: str = "HS256",
) -> str:
    now = int(time.time())
    claims: dict[str, Any] = {
        "sub": sub,
        "tidal:tenant": tenant,
        "exp": now + expires_in,
        "iat": now,
    }
    if audience:
        claims["aud"] = audience
    if role is not None:
        claims["tidal:role"] = role
    if scopes is not None:
        claims["tidal:scopes"] = scopes
    if task is not None:
        claims["tidal:task"] = task
    if budget is not None:
        claims["tidal:token_budget"] = budget
    if models is not None:
        claims["tidal:models"] = models
    if key_id is not None:
        claims["tidal:key_id"] = key_id
    if budget_scope is not None:
        claims["tidal:budget_scope"] = budget_scope
    if rpm is not None:
        claims["tidal:rpm"] = rpm
    if tpm is not None:
        claims["tidal:tpm"] = tpm
    if model_budgets is not None:
        claims["tidal:model_budgets"] = model_budgets
    return jwt.encode(claims, secret, algorithm=algorithm)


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
def usage_repo():
    from tidal.adapters.memory import MemoryUsageRepo

    return MemoryUsageRepo()


@pytest.fixture
def settings():
    from services.modelgateway.config import ModelGatewaySettings

    return ModelGatewaySettings(
        dev_auth_secret=SECRET,
        mock=True,
        ratelimit_rps=1000.0,
        ratelimit_burst=10_000,
        daily_token_quota=1_000_000_000,
        total_timeout_s=5.0,
    )


class RecordingMetrics:
    """Duck-typed metrics sink that records every call."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []

    def _record(self, name: str, *args, **kwargs) -> None:
        self.calls.append((name, args, kwargs))

    def request(self, *args, **kwargs) -> None:
        self._record("request", *args, **kwargs)

    def error(self, *args, **kwargs) -> None:
        self._record("error", *args, **kwargs)

    def observe_latency(self, *args, **kwargs) -> None:
        self._record("latency", *args, **kwargs)

    def observe_first_token(self, *args, **kwargs) -> None:
        self._record("ttft", *args, **kwargs)

    def add_tokens(self, *args, **kwargs) -> None:
        self._record("tokens", *args, **kwargs)

    def ratelimit_denied(self, *args, **kwargs) -> None:
        self._record("ratelimit_denied", *args, **kwargs)

    def ratelimit_degraded(self, *args, **kwargs) -> None:
        self._record("ratelimit_degraded", *args, **kwargs)

    def retry(self, *args, **kwargs) -> None:
        self._record("retry", *args, **kwargs)

    def stream_interrupted(self, *args, **kwargs) -> None:
        self._record("stream_interrupted", *args, **kwargs)

    def usage_missing(self, *args, **kwargs) -> None:
        self._record("usage_missing", *args, **kwargs)

    def budget_breaker_open(self, *args, **kwargs) -> None:
        self._record("budget_breaker_open", *args, **kwargs)

    def breaker_changed(self, *args, **kwargs) -> None:
        self._record("breaker", *args, **kwargs)

    def collector_error(self, *args, **kwargs) -> None:
        self._record("collector_error", *args, **kwargs)

    def budget_decision(self, *args, **kwargs) -> None:
        self._record("budget_decision", *args, **kwargs)

    def budget_unavailable(self, *args, **kwargs) -> None:
        self._record("budget_unavailable", *args, **kwargs)

    def model_denied(self, *args, **kwargs) -> None:
        self._record("model_denied", *args, **kwargs)


def endpoint_set(*endpoints, aliases=None):
    from services.modelgateway.schemas import EndpointSet

    return EndpointSet(endpoints=tuple(endpoints), model_aliases=aliases or {})


def endpoint(name: str, *, models=("m1",), **overrides):
    from services.modelgateway.schemas import EndpointConfig

    data = {
        "name": name,
        "base_url": f"https://{name}.example.com/v1",
        "models": tuple(models),
        "weight": 1.0,
    }
    data.update(overrides)
    return EndpointConfig(**data)


class FirstChoiceRng:
    """Deterministic RNG that always picks the first weighted candidate."""

    def uniform(self, low: float, high: float) -> float:  # noqa: ARG002
        return low


def service_settings(**overrides):
    from services.modelgateway.config import ModelGatewaySettings

    data = {
        "dev_auth_secret": SECRET,
        "mock": False,
        "ratelimit_rps": 1000.0,
        "ratelimit_burst": 10_000,
        "daily_token_quota": 1_000_000_000,
        "total_timeout_s": 2.0,
        "max_attempts": 2,
        "retry_backoff_ms": 0,
    }
    data.update(overrides)
    return ModelGatewaySettings(**data)