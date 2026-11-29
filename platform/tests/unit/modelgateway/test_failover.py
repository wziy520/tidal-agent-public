"""MGW-T06: failover, retry policy and timeout budget (RED first)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.errors import OpenAIError
from services.modelgateway.schemas import ChatCompletionRequest
from services.modelgateway.service import ChatService

from .conftest import (
    SECRET,
    FirstChoiceRng,
    RecordingMetrics,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

OK_BODY = {
    "id": "chatcmpl-ok",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _principal():
    return principal_from_token(
        make_token(), key_provider=HmacKeyProvider(SECRET), audience="model-gateway"
    )


def _request():
    return ChatCompletionRequest.model_validate(
        {"model": "m1", "messages": [{"role": "user", "content": "hi"}]}
    )


def _service(handler, *, settings=None, endpoints=None):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        trust_env=False,
        follow_redirects=False,
    )
    es = endpoints or endpoint_set(
        endpoint("ep-a", models=["m1"]), endpoint("ep-b", models=["m1"])
    )
    return (
        ChatService(
            settings or service_settings(),
            es,
            usage_repo=None,
            redis=None,
            metrics=RecordingMetrics(),
            http_client=client,
            rng=FirstChoiceRng(),
        ),
        client,
    )


@pytest.mark.asyncio
async def test_5xx_on_first_endpoint_fails_over_to_second():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "ep-a.example.com":
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(handler)
    outcome = await svc.complete(_principal(), _request())
    assert outcome.status == 200
    assert outcome.headers["x-tidal-endpoint"] == "ep-b"
    assert calls == ["ep-a.example.com", "ep-b.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_connection_error_fails_over():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "ep-a.example.com":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(handler)
    outcome = await svc.complete(_principal(), _request())
    assert outcome.headers["x-tidal-endpoint"] == "ep-b"
    assert len(calls) == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_400_is_not_retried():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(
            400, json={"error": {"message": "bad request", "type": "invalid_request_error"}}
        )

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 400
    assert calls == ["ep-a.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_total_timeout_maps_to_504_and_cancels_upstream():
    calls: list[str] = []
    cancelled = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        try:
            await asyncio.sleep(1.0)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(handler, settings=service_settings(total_timeout_s=0.05))
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 504
    assert exc.value.code == "upstream_timeout"
    assert calls == ["ep-a.example.com"]
    await asyncio.sleep(0)
    assert cancelled.is_set()
    await client.aclose()


@pytest.mark.asyncio
async def test_open_breaker_endpoint_is_skipped():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(handler)
    for _ in range(5):
        svc.breakers.get("ep-a").record_failure(status=500)
    outcome = await svc.complete(_principal(), _request())
    assert outcome.headers["x-tidal-endpoint"] == "ep-b"
    assert calls == ["ep-b.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_all_breakers_open_returns_503_with_retry_after():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream call expected")

    svc, client = _service(handler)
    for _ in range(5):
        svc.breakers.get("ep-a").record_failure(status=500)
        svc.breakers.get("ep-b").record_failure(status=500)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 503
    assert exc.value.code == "no_healthy_endpoint"
    assert exc.value.retry_after == 30
    await client.aclose()


@pytest.mark.asyncio
async def test_both_endpoints_5xx_returns_stable_error():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(500, json={"error": {"message": "boom"}})

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 502
    assert exc.value.code == "upstream_unavailable"
    assert len(calls) == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_single_endpoint_retries_within_max_attempts():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if len(calls) == 1:
            return httpx.Response(503, json={"error": {"message": "warming"}})
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(
        handler, endpoints=endpoint_set(endpoint("ep-a", models=["m1"]))
    )
    outcome = await svc.complete(_principal(), _request())
    assert outcome.status == 200
    assert calls == ["ep-a.example.com", "ep-a.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_upstream_json_garbage_maps_to_502():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"not-json", headers={"content-type": "application/json"})

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 502
    await client.aclose()