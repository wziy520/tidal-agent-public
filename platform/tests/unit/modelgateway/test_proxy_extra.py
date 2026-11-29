"""Extra coverage: mock streaming, backoff, stream failover edge cases."""

from __future__ import annotations

import json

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
SSE = b'data: {"choices":[{"delta":{"content":"A"}}]}\n\ndata: [DONE]\n\n'


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks) -> None:
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def _principal():
    return principal_from_token(
        make_token(), key_provider=HmacKeyProvider(SECRET), audience="model-gateway"
    )


def _request(stream: bool = False) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(
        {"model": "m1", "messages": [{"role": "user", "content": "hi"}], "stream": stream}
    )


def _service(handler, *, settings=None, endpoints=None, sleeps=None):
    async def fake_sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        trust_env=False,
        follow_redirects=False,
    )
    svc = ChatService(
        settings or service_settings(stream_idle_timeout_s=2.0),
        endpoints
        or endpoint_set(endpoint("ep-a", models=["m1"]), endpoint("ep-b", models=["m1"])),
        usage_repo=None,
        redis=None,
        metrics=RecordingMetrics(),
        http_client=client,
        rng=FirstChoiceRng(),
        sleep=fake_sleep,
    )
    return svc, client


@pytest.mark.asyncio
async def test_mock_stream_never_touches_transport():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("mock mode must be offline")

    svc, client = _service(
        handler,
        settings=service_settings(mock=True, stream_idle_timeout_s=2.0),
        endpoints=endpoint_set(
            endpoint("deepseek-v4.1-flash-1017", models=["deepseek-v4.1-flash-1017"], mock=True)
        ),
    )
    request = ChatCompletionRequest.model_validate(
        {
            "model": "deepseek-v4.1-flash-1017",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        }
    )
    outcome = await svc.stream(_principal(), request)
    raw = b"".join([chunk async for chunk in outcome.chunks])
    assert raw.endswith(b"data: [DONE]\n\n")
    assert calls == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_429_uses_backoff_then_fails_over():
    calls: list[str] = []
    sleeps: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "ep-a.example.com":
            return httpx.Response(429, json={"error": {"message": "slow down"}})
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(
        handler, settings=service_settings(retry_backoff_ms=10), sleeps=sleeps
    )
    outcome = await svc.complete(_principal(), _request())
    assert outcome.status == 200
    assert calls == ["ep-a.example.com", "ep-b.example.com"]
    assert len(sleeps) == 1
    assert 0.007 <= sleeps[0] <= 0.013
    await client.aclose()


@pytest.mark.asyncio
async def test_504_status_fails_over():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "ep-a.example.com":
            return httpx.Response(504, text="gateway timeout")
        return httpx.Response(200, json=OK_BODY)

    svc, client = _service(handler)
    outcome = await svc.complete(_principal(), _request())
    assert outcome.headers["x-tidal-endpoint"] == "ep-b"
    assert len(calls) == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_stream_400_is_final_without_retry():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(400, json={"error": {"message": "bad"}})

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.stream(_principal(), _request(stream=True))
    assert exc.value.status == 400
    assert calls == ["ep-a.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_stream_transport_error_fails_over():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "ep-a.example.com":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=ChunkStream([SSE])
        )

    svc, client = _service(handler)
    outcome = await svc.stream(_principal(), _request(stream=True))
    raw = b"".join([chunk async for chunk in outcome.chunks])
    assert raw == SSE
    assert calls == ["ep-a.example.com", "ep-b.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_stream_all_5xx_returns_502():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(500, json={"error": {"message": "boom"}})

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.stream(_principal(), _request(stream=True))
    assert exc.value.status == 502
    assert len(calls) == 2
    await client.aclose()


@pytest.mark.asyncio
async def test_error_without_json_body_maps_to_its_status():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(418, text="teapot")

    svc, client = _service(handler, endpoints=endpoint_set(endpoint("ep-a", models=["m1"])))
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 418
    await client.aclose()


@pytest.mark.asyncio
async def test_non_object_json_body_rejected():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["not", "an", "object"])

    svc, client = _service(handler, endpoints=endpoint_set(endpoint("ep-a", models=["m1"])))
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 502
    await client.aclose()


@pytest.mark.asyncio
async def test_mock_failure_injection_triggers_failover():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("mock mode must be offline")

    svc, client = _service(
        handler,
        settings=service_settings(mock=True),
        endpoints=endpoint_set(
            endpoint(
                "ep-a", models=["m1"], mock=True, mock_behavior="fail_5xx"
            ),
            endpoint("ep-b", models=["m1"], mock=True),
        ),
    )
    outcome = await svc.complete(_principal(), _request())
    assert outcome.status == 200
    assert outcome.headers["x-tidal-endpoint"] == "ep-b"
    assert calls == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_empty_plan_returns_503():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no call expected")

    svc, client = _service(handler, endpoints=endpoint_set(endpoint("ep-a", models=["m1"])))
    for _ in range(5):
        svc.breakers.get("ep-a").record_failure(status=500)
    with pytest.raises(OpenAIError) as exc:
        await svc.complete(_principal(), _request())
    assert exc.value.status == 503
    assert json.dumps(exc.value.body())
    await client.aclose()