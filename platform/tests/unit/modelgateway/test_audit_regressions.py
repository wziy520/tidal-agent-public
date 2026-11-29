"""Regression tests for the 2026-11-23 gateway logic audit (model-gateway)."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

import httpx
import pytest

from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.budget import MultiBudgetGuard
from services.modelgateway.circuit import BreakerRegistry, BreakerState
from services.modelgateway.errors import OpenAIError
from services.modelgateway.main import create_app
from services.modelgateway.mock import MockUpstream
from services.modelgateway.proxy import ProxyExecutor, build_attempt_plan
from services.modelgateway.schemas import ChatCompletionRequest
from services.modelgateway.service import ChatService
from services.modelgateway.virtual_keys import VirtualKeyRegistry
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


class ChunkStream(httpx.AsyncByteStream):
    def __init__(self, chunks, *, fail_at: int | None = None) -> None:
        self.chunks = list(chunks)
        self.fail_at = fail_at
        self.closed = False

    async def __aiter__(self):
        for index, chunk in enumerate(self.chunks):
            if self.fail_at is not None and index == self.fail_at:
                raise httpx.RemoteProtocolError("abort")
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


def _principal():
    return principal_from_token(
        make_token(task="task-1"),
        key_provider=HmacKeyProvider(SECRET),
        audience="model-gateway",
    )


def _request(**overrides):
    payload = {
        "model": "m1",
        "messages": [{"role": "user", "content": "hi"}],
        **overrides,
    }
    return ChatCompletionRequest.model_validate(payload)


def _service(
    handler,
    *,
    settings=None,
    endpoints=None,
    usage_repo=None,
    metrics=None,
    audit=None,
):
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        trust_env=False,
        follow_redirects=False,
    )
    svc = ChatService(
        settings or service_settings(stream_idle_timeout_s=5.0),
        endpoints or endpoint_set(endpoint("ep-a", models=["m1"])),
        usage_repo=usage_repo,
        redis=None,
        metrics=metrics or RecordingMetrics(),
        http_client=client,
        rng=FirstChoiceRng(),
        audit=audit,
    )
    return svc, client


# --- P1-1: streaming upstream error must not raise ResponseNotRead ---------


@pytest.mark.asyncio
async def test_streaming_upstream_400_returns_openai_error_not_500():
    stream = ChunkStream([b'{"error":{"message":"bad","code":"bad_request"}}'])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            headers={"content-type": "application/json"},
            stream=stream,
        )

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.stream(_principal(), _request(stream=True))
    assert exc.value.status == 400
    assert exc.value.message == "bad"
    assert stream.closed is True
    await client.aclose()


@pytest.mark.asyncio
async def test_streaming_upstream_5xx_exhausted_is_openai_502():
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            headers={"content-type": "application/json"},
            stream=ChunkStream([b'{"error":{"message":"warming"}}']),
        )

    svc, client = _service(handler)
    with pytest.raises(OpenAIError) as exc:
        await svc.stream(_principal(), _request(stream=True))
    assert exc.value.status == 502
    await client.aclose()


# --- P1-2 / P1-3: breaker half-open and auth accounting ---------------------


class FakeTime:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def test_half_open_probe_with_client_error_recovers():
    clock = FakeTime()
    registry = BreakerRegistry(clock=clock, failure_threshold=1, open_s=30.0)
    registry.record_failure("ep-a", 500)
    assert registry.state("ep-a") is BreakerState.OPEN
    clock.now += 30.0
    assert registry.allow("ep-a") is True  # probe claimed
    registry.record_failure("ep-a", 404)  # unreachable-retry 4xx
    assert registry.state("ep-a") is BreakerState.CLOSED
    assert registry.allow("ep-a") is True
    assert registry.state("ep-a") is BreakerState.CLOSED


def test_half_open_probe_abort_releases_slot():
    clock = FakeTime()
    registry = BreakerRegistry(clock=clock, failure_threshold=1, open_s=30.0)
    registry.record_failure("ep-a", 500)
    clock.now += 30.0
    assert registry.allow("ep-a") is True
    registry.release_probe("ep-a")
    assert registry.allow("ep-a") is True


def test_auth_errors_are_counted_and_open_the_breaker():
    clock = FakeTime()
    registry = BreakerRegistry(clock=clock, failure_threshold=3, open_s=30.0)
    for _ in range(3):
        registry.record_failure("ep-a", 401)
    assert registry.auth_error("ep-a") is True
    assert registry.state("ep-a") is BreakerState.OPEN


@pytest.mark.asyncio
async def test_executor_half_open_probe_survives_a_400():
    class Upstream:
        def __init__(self) -> None:
            self.calls = 0

        async def post(self, _ep, _payload, _headers, *, timeout_s):
            del timeout_s
            self.calls += 1
            return httpx.Response(400, json={"error": {"message": "bad args"}})

    clock = FakeTime()
    breakers = BreakerRegistry(clock=clock, failure_threshold=1, open_s=30.0)
    breakers.record_failure("ep-a", 500)
    clock.now += 30.0
    executor = ProxyExecutor(
        service_settings(max_attempts=1, retry_backoff_ms=0),
        Upstream(),
        MockUpstream(),
        breakers,
        RecordingMetrics(),
        sleep=_no_sleep,
        monotonic=clock,
        rng=FirstChoiceRng(),
    )
    with pytest.raises(OpenAIError):
        await executor.complete((endpoint("ep-a"),), {"model": "m1"}, lambda _ep: {})
    assert breakers.state("ep-a") is BreakerState.CLOSED


async def _no_sleep(_delay: float) -> None:
    return None


# --- P1-4: alias / endpoint name must be rewritten before upstream ---------


@pytest.mark.asyncio
async def test_alias_is_rewritten_to_canonical_model_in_payload():
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        import json

        seen.append(json.loads(request.content)["model"])
        return httpx.Response(
            200,
            json={
                "id": "c",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    svc, client = _service(
        handler,
        endpoints=endpoint_set(
            endpoint("ep-a", models=["m-real"]), aliases={"default": "m-real"}
        ),
    )
    await svc.complete(_principal(), _request(model="default"))
    await svc.complete(_principal(), _request(model="ep-a"))
    assert seen == ["m-real", "m-real"]
    await client.aclose()


# --- P1-5: virtual keys authenticate and revoke transitively ---------------


@pytest.mark.asyncio
async def test_virtual_key_token_authenticates_and_root_revoke_is_transitive():
    registry = VirtualKeyRegistry(clock=lambda: datetime.now(UTC))
    root = await registry.issue_root(owner_uid="admin")
    tenant = await registry.issue_tenant(
        parent_token=root.token,
        tenant_id="tenant-1",
        owner_uid="u-1",
        allowed_models=frozenset({"m1"}),
        ttl_s=600,
    )
    task = await registry.issue_task(
        parent_token=tenant.token,
        task_id="task-1",
        owner_uid="u-1",
        ttl_s=300,
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "c",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    es = endpoint_set(endpoint("ep-a", models=["m1"]))
    app = create_app(
        service_settings(),
        endpoint_set=es,
        usage_repo=MemoryUsageRepo(),
        transport=httpx.MockTransport(handler),
        metrics=RecordingMetrics(),
        rng=FirstChoiceRng(),
        virtual_keys=registry,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gw.test"
    ) as client:
        ok = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {task.token}"},
        )
        assert ok.status_code == 200

        assert await registry.revoke(root.key.key_id, actor="admin") == 3
        denied = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers={"Authorization": f"Bearer {task.token}"},
        )
        assert denied.status_code == 401


# --- P2-1: budget fail_mode=open must apply when the breaker is open -------


class _OpenBreaker:
    def allow(self) -> bool:
        return False

    def record_failure(self, *_args) -> None:  # pragma: no cover
        return None

    def record_success(self) -> None:  # pragma: no cover
        return None


@pytest.mark.asyncio
async def test_budget_fail_open_ignores_open_breaker():
    principal = principal_from_token(
        make_token(task="task-1", budget=100),
        key_provider=HmacKeyProvider(SECRET),
        audience="model-gateway",
    )
    guard = MultiBudgetGuard(
        None,
        fail_mode="open",
        breaker=_OpenBreaker(),
        metrics=RecordingMetrics(),
    )
    result = await guard.check(principal, "m1")
    assert result.allowed is True


# --- P2-2: usage on an upstream error body is still metered ----------------


@pytest.mark.asyncio
async def test_usage_on_error_body_is_metered(usage_repo):
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={
                "error": {"message": "context too long"},
                "usage": {"prompt_tokens": 9, "completion_tokens": 1, "total_tokens": 10},
            },
        )

    svc, client = _service(handler, usage_repo=usage_repo)
    with pytest.raises(OpenAIError):
        await svc.complete(_principal(), _request())
    assert [record.tokens for record in usage_repo._records] == [10]
    await client.aclose()


# --- P2-3: relay always closes the upstream stream -------------------------


@pytest.mark.asyncio
async def test_relay_closes_upstream_even_when_metering_fails():
    stream = ChunkStream([b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n'])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )

    svc, client = _service(handler)

    async def boom(_usage, _principal, _model):
        raise RuntimeError("meter exploded")

    svc._meter = boom  # type: ignore[assignment]
    outcome = await svc.stream(_principal(), _request(stream=True))
    chunks = [chunk async for chunk in outcome.chunks]
    assert b"A" in b"".join(chunks)
    assert stream.closed is True
    await client.aclose()


# --- P2-4: interleaved retry plan respects endpoint max_attempts -----------


def test_attempt_plan_interleaves_endpoint_retries():
    a = endpoint("ep-a", max_attempts=2)
    b = endpoint("ep-b", max_attempts=1)
    plan = build_attempt_plan((a, b), 5)
    assert [ep.name for ep in plan] == ["ep-a", "ep-b", "ep-a", "ep-b", "ep-a"]
    assert plan == (a, b, a, b, a)


# --- P2-5: per-endpoint concurrency is enforced ----------------------------


@pytest.mark.asyncio
async def test_per_endpoint_concurrency_limits_inflight_requests():
    active = 0
    peak = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.05)
        active -= 1
        return httpx.Response(
            200,
            json={
                "id": "c",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            },
        )

    svc, client = _service(
        handler,
        settings=service_settings(per_endpoint_concurrency=1, max_attempts=1),
    )
    results = await asyncio.gather(
        svc.complete(_principal(), _request()),
        svc.complete(_principal(), _request()),
    )
    assert [result.status for result in results] == [200, 200]
    assert peak == 1
    await client.aclose()

# --- P2-6: honest usage-estimated header for declared-capable endpoints ----


@pytest.mark.asyncio
async def test_usage_estimated_header_is_false_only_when_usage_is_reported():
    frames = [
        b'data: {"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":1,'
        b'"total_tokens":3}}\n\n',
        b"data: [DONE]\n\n",
    ]

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=ChunkStream(frames),
        )

    svc, client = _service(
        handler,
        endpoints=endpoint_set(
            endpoint("ep-a", models=["m1"], stream_usage_supported=True)
        ),
    )
    request = ChatCompletionRequest.model_validate(
        {
            "model": "m1",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
            "stream_options": {"include_usage": True},
        }
    )
    outcome = await svc.stream(_principal(), request)
    _chunks = [chunk async for chunk in outcome.chunks]
    assert outcome.headers["x-tidal-usage-estimated"] == "false"
    await client.aclose()


# --- P3-7: interrupted streams are logged and audited ----------------------


@pytest.mark.asyncio
async def test_interrupted_stream_writes_an_audit_entry():
    from tidal.adapters.memory import MemoryAuditRepo

    audit = MemoryAuditRepo()
    stream = ChunkStream([b"data: ok\n\n"], fail_at=0)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=stream
        )

    svc, client = _service(handler, audit=audit)
    outcome = await svc.stream(_principal(), _request(stream=True))
    chunks = [chunk async for chunk in outcome.chunks]
    assert b"stream_interrupted" in b"".join(chunks)
    entries, _total = await audit.query(None, 1, 20)
    assert any(entry.action == "model.stream_interrupted" for entry in entries)
    await client.aclose()
