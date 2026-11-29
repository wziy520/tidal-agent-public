"""MGW-T03 + MGW-T09: non-stream proxy, metering, budget and quota gates (RED)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.errors import OpenAIError
from services.modelgateway.schemas import ChatCompletionRequest
from services.modelgateway.service import ChatService
from tidal.errors import QuotaExceeded
from tidal.models import UsageRecord

from .conftest import (
    SECRET,
    FirstChoiceRng,
    RecordingMetrics,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

UPSTREAM_BODY = {
    "id": "chatcmpl-123",
    "object": "chat.completion",
    "created": 1_700_000_000,
    "model": "m1",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
}


def _payload(**overrides) -> dict:
    data = {"model": "m1", "messages": [{"role": "user", "content": "hello"}]}
    data.update(overrides)
    return data


def _principal(token: str | None = None):
    return principal_from_token(
        token or make_token(task="task-1"),
        key_provider=HmacKeyProvider(SECRET),
        audience="model-gateway",
    )


def _service(handler, *, settings=None, redis=None, usage_repo=None, clock=None):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(2.0),
        trust_env=False,
        follow_redirects=False,
    )
    metrics = RecordingMetrics()
    es = endpoint_set(endpoint("ep-a", models=["m1"]))
    svc = ChatService(
        settings or service_settings(),
        es,
        usage_repo=usage_repo,
        redis=redis,
        metrics=metrics,
        http_client=client,
        rng=FirstChoiceRng(),
        clock=clock,
    )
    return svc, metrics, client


@pytest.mark.asyncio
async def test_non_stream_passthrough_and_metering(usage_repo):
    seen: list[dict] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"url": str(request.url), "headers": dict(request.headers), "json": request.content})
        return httpx.Response(200, json=UPSTREAM_BODY)

    svc, metrics, client = _service(handler, usage_repo=usage_repo)
    outcome = await svc.complete(
        _principal(), ChatCompletionRequest.model_validate(_payload(tenant="evil", user="x"))
    )

    assert outcome.status == 200
    assert outcome.body["id"] == "chatcmpl-123"
    assert outcome.body["choices"] == UPSTREAM_BODY["choices"]
    assert outcome.headers["x-tidal-endpoint"] == "ep-a"
    assert outcome.headers["x-tidal-model"] == "m1"
    assert outcome.headers["x-tidal-usage-estimated"] == "false"
    assert outcome.headers["x-tidal-request-id"]
    assert seen[0]["url"] == "https://ep-a.example.com/v1/chat/completions"
    assert "authorization" not in seen[0]["headers"]
    assert b"evil" not in seen[0]["json"]

    records: list[UsageRecord] = usage_repo._records  # test inspects the fake
    assert len(records) == 1
    assert records[0].tenant_id == "tenant-1"
    assert records[0].task_id == "task-1"
    assert records[0].tokens == 6
    assert records[0].tokens_in == 4
    assert records[0].tokens_out == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_missing_usage_is_estimated_and_injected(usage_repo):
    body = {k: v for k, v in UPSTREAM_BODY.items() if k != "usage"}

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=body)

    svc, _, client = _service(handler, usage_repo=usage_repo)
    outcome = await svc.complete(_principal(), ChatCompletionRequest.model_validate(_payload()))

    assert outcome.headers["x-tidal-usage-estimated"] == "true"
    assert outcome.body["usage"]["total_tokens"] > 0
    assert body.get("usage") is None  # upstream object untouched
    assert usage_repo._records[0].tokens == outcome.body["usage"]["total_tokens"]
    await client.aclose()


@pytest.mark.asyncio
async def test_token_budget_exhausted_blocks_before_upstream(redis, usage_repo):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=UPSTREAM_BODY)

    await redis.set("mgw:budget:task-1", "100")
    svc, _, client = _service(handler, redis=redis, usage_repo=usage_repo)
    token = make_token(task="task-1", budget=100)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(token), ChatCompletionRequest.model_validate(_payload()))
    assert exc.value.status == 429
    assert exc.value.code == "token_budget_exceeded"
    assert calls == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_daily_quota_exhausted_blocks_before_upstream(redis, usage_repo):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=UPSTREAM_BODY)

    from zoneinfo import ZoneInfo

    fixed = datetime(2026, 11, 22, 12, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
    await usage_repo.record(
        UsageRecord(
            tenant_id="tenant-1",
            task_id="old",
            ts=fixed.astimezone(UTC),
            tokens=1000,
        )
    )
    settings = service_settings(daily_token_quota=1000)
    svc, _, client = _service(
        handler, settings=settings, redis=redis, usage_repo=usage_repo, clock=lambda: fixed
    )
    with pytest.raises(QuotaExceeded) as exc:
        await svc.complete(_principal(), ChatCompletionRequest.model_validate(_payload()))
    assert exc.value.code == "quota_exceeded"
    assert exc.value.retry_after_s >= 1
    assert calls == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_rate_limit_rejects_second_request(redis, usage_repo):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=UPSTREAM_BODY)

    settings = service_settings(ratelimit_rps=0.001, ratelimit_burst=1)
    svc, metrics, client = _service(handler, settings=settings, redis=redis, usage_repo=usage_repo)
    await svc.complete(_principal(), ChatCompletionRequest.model_validate(_payload()))
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), ChatCompletionRequest.model_validate(_payload()))
    assert exc.value.status == 429
    assert exc.value.code == "rate_limit_exceeded"
    assert exc.value.retry_after >= 1
    assert calls == 1
    assert any(call[0] == "ratelimit_denied" for call in metrics.calls)
    await client.aclose()


@pytest.mark.asyncio
async def test_unknown_model_is_404_without_upstream_call(usage_repo):
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=UPSTREAM_BODY)

    svc, _, client = _service(handler, usage_repo=usage_repo)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(
            _principal(),
            ChatCompletionRequest.model_validate(_payload(model="not-a-model")),
        )
    assert exc.value.status == 404
    assert exc.value.code == "model_not_found"
    assert calls == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_metering_failure_does_not_fail_request(usage_repo):
    class BrokenRepo:
        async def record(self, record):  # noqa: ARG002
            raise RuntimeError("usage down")

        async def daily_totals(self, tenant_id, day):
            return UsageRecord(
                tenant_id=tenant_id,
                task_id="aggregate",
                ts=datetime(2026, 11, 22, tzinfo=UTC),
                tokens=0,
            )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=UPSTREAM_BODY)

    svc, _, client = _service(handler, usage_repo=BrokenRepo())
    outcome = await svc.complete(_principal(), ChatCompletionRequest.model_validate(_payload()))
    assert outcome.status == 200
    assert svc.meter.pending == 1
    await client.aclose()