"""MGW-T04: raw-byte SSE passthrough and stream error semantics (RED first)."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.schemas import ChatCompletionRequest
from services.modelgateway.service import ChatService
from tidal.adapters.memory import MemoryUsageRepo

from .conftest import (
    SECRET,
    FirstChoiceRng,
    RecordingMetrics,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

SSE_BYTES = (
    b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"A"}}]}\n\n'
    b'data: {"id":"c1","choices":[{"index":0,"delta":{"content":"B"}}]}\n\n'
    b": keep-alive comment\n\n"
    b'data: {"id":"c1","choices":[],"usage":{"prompt_tokens":4,"completion_tokens":3,"total_tokens":7}}\n\n'
    b"data: [DONE]\n\n"
)
ERROR_PREFIX = b'data: {"error":'


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, delay_before: dict[int, float] | None = None, fail_at: int | None = None):
        self._chunks = list(chunks)
        self._delay = delay_before or {}
        self._fail_at = fail_at
        self.closed = False

    async def __aiter__(self):
        for index, chunk in enumerate(self._chunks):
            delay = self._delay.get(index)
            if delay:
                await asyncio.sleep(delay)
            if self._fail_at is not None and index == self._fail_at:
                raise httpx.RemoteProtocolError("upstream abort")
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _principal():
    return principal_from_token(
        make_token(task="task-1"), key_provider=HmacKeyProvider(SECRET), audience="model-gateway"
    )


def _request(stream_options=None):
    payload = {"model": "m1", "messages": [{"role": "user", "content": "hi"}], "stream": True}
    if stream_options is not None:
        payload["stream_options"] = stream_options
    return ChatCompletionRequest.model_validate(payload)


def _service(handler, *, settings=None, usage_repo=None):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        trust_env=False,
        follow_redirects=False,
    )
    es = endpoint_set(endpoint("ep-a", models=["m1"]), endpoint("ep-b", models=["m1"]))
    svc = ChatService(
        settings or service_settings(stream_idle_timeout_s=5.0),
        es,
        usage_repo=usage_repo,
        redis=None,
        metrics=RecordingMetrics(),
        http_client=client,
        rng=FirstChoiceRng(),
    )
    return svc, client


async def _collect(outcome):
    return b"".join([chunk async for chunk in outcome.chunks])


@pytest.mark.asyncio
async def test_raw_bytes_pass_through_exactly(usage_repo):
    stream = ChunkStream([SSE_BYTES[:40], SSE_BYTES[40:120], SSE_BYTES[120:]])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=stream,
        )

    svc, client = _service(handler, usage_repo=usage_repo)
    outcome = await svc.stream(_principal(), _request())
    raw = await _collect(outcome)

    assert raw == SSE_BYTES
    assert outcome.headers["x-tidal-endpoint"] == "ep-a"
    assert outcome.headers["cache-control"] == "no-cache"
    assert usage_repo._records[0].tokens == 7
    assert usage_repo._records[0].tokens_in == 4
    assert usage_repo._records[0].tokens_out == 3
    assert stream.closed is True
    await client.aclose()


@pytest.mark.asyncio
async def test_abort_after_first_byte_emits_one_error_and_no_failover():
    calls: list[str] = []
    stream = ChunkStream([b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n', b""], fail_at=1)

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    svc, client = _service(handler)
    outcome = await svc.stream(_principal(), _request())
    raw = await _collect(outcome)

    assert raw.startswith(b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n')
    assert raw.count(ERROR_PREFIX) == 1
    error_line = raw.split(ERROR_PREFIX, 1)[1].split(b"\n\n", 1)[0]
    error_event = json.loads(b'{"error":' + error_line)
    assert error_event["error"]["code"] == "stream_interrupted"
    assert calls == ["ep-a.example.com"]  # no second endpoint request
    await client.aclose()


@pytest.mark.asyncio
async def test_client_disconnect_closes_upstream_and_meters():
    stream = ChunkStream([b"data: one\n\n", b"data: two\n\n"])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    svc_repo = MemoryUsageRepo()
    svc, client = _service(handler, usage_repo=svc_repo)
    outcome = await svc.stream(_principal(), _request())
    first = await outcome.chunks.__anext__()
    assert first == b"data: one\n\n"
    await outcome.chunks.aclose()

    assert stream.closed is True
    assert len(svc_repo._records) == 1
    await client.aclose()


@pytest.mark.asyncio
async def test_idle_timeout_emits_error_event_without_retry():
    calls: list[str] = []
    stream = ChunkStream(
        [b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n', b"data: late\n\n"],
        delay_before={1: 0.2},
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    svc, client = _service(handler, settings=service_settings(stream_idle_timeout_s=0.05))
    outcome = await svc.stream(_principal(), _request())
    raw = await _collect(outcome)

    assert b"content" in raw
    assert ERROR_PREFIX in raw
    assert calls == ["ep-a.example.com"]
    await client.aclose()


@pytest.mark.asyncio
async def test_estimated_usage_when_no_usage_event(usage_repo):
    stream = ChunkStream([b'data: {"choices":[{"delta":{"content":"hello"}}]}\n\n', b"data: [DONE]\n\n"])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=stream)

    svc, client = _service(handler, usage_repo=usage_repo)
    request = ChatCompletionRequest.model_validate(
        {"model": "m1", "messages": [{"role": "user", "content": "hi"}], "stream": True,
         "stream_options": {"include_usage": True}}
    )
    outcome = await svc.stream(_principal(), request)
    await _collect(outcome)

    # The upstream ignored include_usage; the recorded value is estimated, so
    # the conservative pre-stream header must say so.
    assert outcome.headers["x-tidal-usage-estimated"] == "true"
    assert any(call[0] == "usage_missing" for call in svc.metrics.calls)
    assert usage_repo._records[0].tokens > 0
    await client.aclose()


@pytest.mark.asyncio
async def test_pre_first_byte_error_fails_over():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "ep-a.example.com":
            return httpx.Response(503, json={"error": {"message": "warming"}})
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream([b"data: ok\n\n", b"data: [DONE]\n\n"]),
        )

    svc, client = _service(handler)
    outcome = await svc.stream(_principal(), _request())
    assert outcome.headers["x-tidal-endpoint"] == "ep-b"
    raw = await _collect(outcome)
    assert raw == b"data: ok\n\ndata: [DONE]\n\n"
    assert calls == ["ep-a.example.com", "ep-b.example.com"]
    await client.aclose()