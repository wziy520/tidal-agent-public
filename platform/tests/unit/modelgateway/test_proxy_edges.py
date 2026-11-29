"""ProxyExecutor failure branches: breaker skip, deadline, backoff, exhausted, mock.

The executor owns the retry/failover policy for completions and for streams
before the first byte reaches the client; once streaming starts no retry is
allowed.  These tests pin every terminal error mapping.
"""

from __future__ import annotations

import httpx
import pytest

from services.modelgateway.circuit import BreakerRegistry
from services.modelgateway.errors import OpenAIError
from services.modelgateway.mock import MockUpstream
from services.modelgateway.proxy import ProxyExecutor, build_attempt_plan

from .conftest import FirstChoiceRng, RecordingMetrics, endpoint, service_settings

OK_BODY = {
    "id": "chatcmpl-proxy",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


class FakeStreamContext:
    def __init__(self, effect) -> None:
        self._effect = effect
        self.exited = False

    async def __aenter__(self):
        if isinstance(self._effect, BaseException):
            raise self._effect
        return self._effect

    async def __aexit__(self, *_exc: object) -> None:
        self.exited = True


class FakeUpstream:
    def __init__(self, *effects) -> None:
        self._effects = list(effects)
        self.post_calls: list[str] = []
        self.stream_calls: list[str] = []

    async def post(self, ep, payload, headers, *, timeout_s):  # noqa: ANN001, ARG002
        self.post_calls.append(ep.name)
        effect = self._effects.pop(0)
        if isinstance(effect, BaseException):
            raise effect
        return effect

    def stream(self, ep, payload, headers):  # noqa: ANN001, ARG002
        self.stream_calls.append(ep.name)
        return FakeStreamContext(self._effects.pop(0))


async def _noop_sleep(_delay: float) -> None:
    return None


def _executor(*effects, settings=None, mock=None, monotonic=None, sleep=None):
    settings = settings or service_settings(
        max_attempts=1, retry_backoff_ms=0, total_timeout_s=2.0
    )
    upstream = FakeUpstream(*effects)
    clock = monotonic or (lambda: 0.0)
    breakers = BreakerRegistry(clock=clock, failure_threshold=1, open_s=1000.0)
    metrics = RecordingMetrics()
    executor = ProxyExecutor(
        settings,
        upstream,
        mock or MockUpstream(),
        breakers,
        metrics,
        sleep=sleep or _noop_sleep,
        monotonic=clock,
        rng=FirstChoiceRng(),
    )
    return executor, upstream, breakers, metrics


def test_build_attempt_plan_zero_budget_is_empty():
    ep = endpoint("ep-a")
    assert build_attempt_plan((ep,), 0) == ()


@pytest.mark.asyncio
async def test_all_breakers_open_returns_no_healthy_endpoint():
    ep = endpoint("ep-a", models=["m1"])
    executor, upstream, breakers, _ = _executor()
    breakers.record_failure("ep-a", 500)

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 503
    assert exc.value.code == "no_healthy_endpoint"
    assert upstream.post_calls == []


@pytest.mark.asyncio
async def test_deadline_already_exceeded_before_dispatch():
    ep = endpoint("ep-a", models=["m1"])
    ticks = iter([0.0, 10.0, 10.0])
    executor, upstream, _, _ = _executor(
        settings=service_settings(total_timeout_s=0.5, max_attempts=1),
        monotonic=lambda: next(ticks),
    )

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 504
    assert upstream.post_calls == []


@pytest.mark.asyncio
async def test_dispatch_timeout_exhausts_to_504():
    ep = endpoint("ep-a", models=["m1"])
    executor, upstream, _, _ = _executor(TimeoutError())

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 504
    assert exc.value.code == "upstream_timeout"
    assert upstream.post_calls == ["ep-a"]


@pytest.mark.asyncio
async def test_transport_error_exhausts_to_502():
    ep = endpoint("ep-a", models=["m1"])
    executor, _, _, _ = _executor(httpx.ConnectError("refused"))

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 502
    assert exc.value.code == "upstream_unavailable"


@pytest.mark.asyncio
async def test_upstream_429_preserves_body_message_as_rate_limit_error():
    ep = endpoint("ep-a", models=["m1"])
    response = httpx.Response(
        429, json={"error": {"message": "slow down", "code": "provider_code"}}
    )
    executor, _, _, _ = _executor(response)

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 429
    assert exc.value.code == "upstream_rate_limited"
    assert exc.value.message == "slow down"
    assert exc.value.retry_after == 1


@pytest.mark.asyncio
async def test_upstream_5xx_uses_body_message():
    ep = endpoint("ep-a", models=["m1"])
    response = httpx.Response(500, json={"error": {"message": "boom"}})
    executor, _, _, _ = _executor(response)

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 502
    assert exc.value.code == "upstream_unavailable"
    assert "boom" in exc.value.message


@pytest.mark.asyncio
async def test_non_json_error_body_falls_back_to_status_message():
    ep = endpoint("ep-a", models=["m1"])
    executor, _, _, _ = _executor(httpx.Response(400, content=b"nope"))

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 400
    assert exc.value.type == "invalid_request_error"
    assert "400" in exc.value.message


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [408, 504])
async def test_gateway_timeout_statuses_map_to_504(status):
    ep = endpoint("ep-a", models=["m1"])
    executor, _, _, _ = _executor(httpx.Response(status, json={}))

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 504
    assert exc.value.code == "upstream_timeout"


@pytest.mark.asyncio
async def test_invalid_json_success_body_maps_to_502():
    ep = endpoint("ep-a", models=["m1"])
    executor, _, _, _ = _executor(httpx.Response(200, content=b"not-json"))

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 502


@pytest.mark.asyncio
async def test_non_object_success_body_maps_to_502():
    ep = endpoint("ep-a", models=["m1"])
    executor, _, _, _ = _executor(httpx.Response(200, json=[1, 2]))

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 502
    assert exc.value.code == "upstream_unavailable"


@pytest.mark.asyncio
async def test_retryable_status_backs_off_then_succeeds():
    first = endpoint("ep-a", models=["m1"])
    second = endpoint("ep-b", models=["m1"])
    sleeps: list[float] = []

    async def record_sleep(delay: float) -> None:
        sleeps.append(delay)

    executor, upstream, _, metrics = _executor(
        httpx.Response(503, json={"error": {"message": "warming"}}),
        httpx.Response(200, json=OK_BODY),
        settings=service_settings(max_attempts=1, retry_backoff_ms=10),
        sleep=record_sleep,
    )

    result = await executor.complete(
        (first, second), {"model": "m1"}, lambda _ep: {}
    )

    assert result.endpoint.name == "ep-b"
    assert upstream.post_calls == ["ep-a", "ep-b"]
    assert len(sleeps) == 1
    assert any(call[0] == "retry" for call in metrics.calls)


@pytest.mark.asyncio
async def test_backoff_past_deadline_returns_terminal_status_error():
    first = endpoint("ep-a", models=["m1"])
    second = endpoint("ep-b", models=["m1"])
    executor, upstream, _, _ = _executor(
        httpx.Response(503, json={"error": {"message": "warming"}}),
        httpx.Response(200, json=OK_BODY),
        settings=service_settings(
            max_attempts=1, retry_backoff_ms=1000, total_timeout_s=0.001
        ),
    )

    with pytest.raises(OpenAIError) as exc:
        await executor.complete((first, second), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 502
    assert upstream.post_calls == ["ep-a"]


@pytest.mark.asyncio
async def test_stream_dispatch_timeout_exhausts_without_retry_after_first_byte():
    ep = endpoint("ep-a", models=["m1"])
    executor, upstream, _, _ = _executor(TimeoutError())

    with pytest.raises(OpenAIError) as exc:
        await executor.open_stream((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 504
    assert upstream.stream_calls == ["ep-a"]


@pytest.mark.asyncio
async def test_stream_transport_error_exhausts_to_502():
    ep = endpoint("ep-a", models=["m1"])
    executor, _, _, _ = _executor(httpx.ConnectError("refused"))

    with pytest.raises(OpenAIError) as exc:
        await executor.open_stream((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 502


@pytest.mark.asyncio
async def test_stream_retryable_status_fails_over_to_second_endpoint():
    first = endpoint("ep-a", models=["m1"])
    second = endpoint("ep-b", models=["m1"])
    success = httpx.Response(
        200,
        headers={"content-type": "text/event-stream"},
        content=b"data: ok\n\n",
    )
    executor, upstream, _, _ = _executor(
        httpx.Response(503, json={"error": {"message": "warming"}}), success
    )

    session = await executor.open_stream(
        (first, second), {"model": "m1"}, lambda _ep: {}
    )

    assert session.endpoint.name == "ep-b"
    assert session.response.status_code == 200
    assert upstream.stream_calls == ["ep-a", "ep-b"]
    await session.aclose()


@pytest.mark.asyncio
async def test_stream_client_error_is_final():
    ep = endpoint("ep-a", models=["m1"])
    executor, upstream, _, _ = _executor(
        httpx.Response(400, json={"error": {"message": "bad request"}})
    )

    with pytest.raises(OpenAIError) as exc:
        await executor.open_stream((ep,), {"model": "m1"}, lambda _ep: {})

    assert exc.value.status == 400
    assert upstream.stream_calls == ["ep-a"]


@pytest.mark.asyncio
async def test_mock_mode_skips_upstream_for_complete_and_stream():
    ep = endpoint("ep-a", models=["m1"])
    executor, upstream, _, _ = _executor(
        settings=service_settings(mock=True, total_timeout_s=2.0)
    )

    completed = await executor.complete(
        (ep,), {"model": "m1", "messages": []}, lambda _ep: {}
    )
    assert completed.body["object"] == "chat.completion"
    assert completed.body["usage"]["total_tokens"] > 0

    session = await executor.open_stream(
        (ep,), {"model": "m1", "messages": []}, lambda _ep: {}
    )
    raw = b"".join([chunk async for chunk in session.response.aiter_raw()])
    assert b"data: [DONE]" in raw
    await session.aclose()

    assert upstream.post_calls == []
    assert upstream.stream_calls == []