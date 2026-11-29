"""MGW-T10: deterministic mock upstream and fault injection (RED first)."""

from __future__ import annotations

import json

import httpx
import pytest

from services.modelgateway.mock import MockUpstream, request_digest


def _payload(**overrides) -> dict:
    data = {
        "model": "deepseek-v4.1-flash-1017",
        "messages": [{"role": "user", "content": "hello mock"}],
    }
    data.update(overrides)
    return data


def _events(raw: bytes) -> list[str]:
    return [line[len("data: ") :] for line in raw.decode().splitlines() if line.startswith("data: ")]


@pytest.mark.asyncio
async def test_non_stream_response_is_deterministic():
    upstream = MockUpstream()
    first = await upstream.complete(_payload())
    second = await upstream.complete(_payload())

    assert first.status_code == second.status_code == 200
    body_a = first.json()
    body_b = second.json()
    assert body_a == body_b
    assert body_a["id"].startswith("chatcmpl-mock-")
    assert body_a["id"] == body_b["id"]
    assert body_a["choices"][0]["message"]["content"] == (
        f"[mock:{request_digest(_payload())[:12]}] deterministic response"
    )
    assert body_a["usage"]["total_tokens"] > 0


@pytest.mark.asyncio
async def test_different_requests_produce_different_ids():
    upstream = MockUpstream()
    a = (await upstream.complete(_payload())).json()
    b = (await upstream.complete(_payload(model="other-model"))).json()
    assert a["id"] != b["id"]


@pytest.mark.asyncio
async def test_stream_chunks_are_fixed_size_and_end_with_usage_done():
    upstream = MockUpstream()
    response = await upstream.stream(_payload())
    raw = b"".join([chunk async for chunk in response.aiter_raw()])
    events = _events(raw)

    assert events[-1] == "[DONE]"
    usage_event = json.loads(events[-2])
    assert usage_event["usage"]["total_tokens"] > 0

    content = "".join(
        json.loads(event)["choices"][0]["delta"].get("content", "")
        for event in events[:-2]
        if json.loads(event).get("choices")
    )
    expected = f"[mock:{request_digest(_payload())[:12]}] deterministic response"
    assert content == expected
    content_events = [
        json.loads(event)["choices"][0]["delta"]["content"]
        for event in events
        if event != "[DONE]" and json.loads(event).get("choices")
        and json.loads(event)["choices"][0]["delta"].get("content")
    ]
    assert all(len(piece) == 8 for piece in content_events[:-1])
    assert len(content_events[-1]) <= 8


@pytest.mark.asyncio
async def test_fault_injection_behaviors():
    upstream = MockUpstream()
    assert (await upstream.complete(_payload(), behavior="fail_5xx")).status_code == 503
    assert (await upstream.complete(_payload(), behavior="rate_limit")).status_code == 429
    with pytest.raises((httpx.TimeoutException, TimeoutError)):
        await upstream.complete(_payload(), behavior="timeout")


@pytest.mark.asyncio
async def test_stream_abort_raises_after_partial_output():
    upstream = MockUpstream()
    response = await upstream.stream(_payload(), behavior="stream_abort")
    received = []
    with pytest.raises(httpx.RemoteProtocolError):
        async for chunk in response.aiter_raw():
            received.append(chunk)
    assert received  # some bytes were emitted before the failure