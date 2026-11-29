"""MGW-T01/T02/T03/T04: HTTP surface, health and readiness (RED first)."""

from __future__ import annotations

import json

import httpx
import pytest

from services.modelgateway.main import create_app
from services.modelgateway.metrics import GatewayMetrics

from .conftest import (
    SECRET,
    FirstChoiceRng,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

OK_BODY = {
    "id": "chatcmpl-api",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}


class SSEStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk


def _app(handler, *, settings=None, es=None, redis=None, usage_repo=None):
    from tidal.adapters.memory import MemoryUsageRepo

    app = create_app(
        settings or service_settings(stream_idle_timeout_s=2.0),
        endpoint_set=es or endpoint_set(endpoint("ep-a", models=["m1"])),
        usage_repo=usage_repo or MemoryUsageRepo(),
        redis=redis,
        transport=httpx.MockTransport(handler),
        metrics=GatewayMetrics(),
        rng=FirstChoiceRng(),
    )
    return app


def _client(app) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://gateway.test"
    )


def _headers(**overrides) -> dict:
    headers = {"Authorization": f"Bearer {make_token()}"}
    headers.update(overrides)
    return headers


@pytest.mark.asyncio
async def test_models_endpoint_dedupes_and_hides_upstreams():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("models listing must not call upstream")

    es = endpoint_set(
        endpoint("ep-a", models=["m1", "m2"]),
        endpoint("ep-b", models=["m1"]),
    )
    async with _client(_app(handler, es=es)) as client:
        response = await client.get("/v1/models", headers=_headers())

    assert response.status_code == 200
    payload = response.json()
    assert payload["object"] == "list"
    ids = [item["id"] for item in payload["data"]]
    assert ids == ["m1", "m2"]
    assert "example.com" not in response.text
    assert payload["data"][0]["x_tidal_endpoints"] == ["ep-a", "ep-b"]


@pytest.mark.asyncio
async def test_models_requires_auth():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    async with _client(_app(handler)) as client:
        response = await client.get("/v1/models")
    assert response.status_code == 401
    assert 'error="invalid_token"' in response.headers["www-authenticate"]


@pytest.mark.asyncio
async def test_completions_happy_path_and_headers():
    calls: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=OK_BODY)

    async with _client(_app(handler)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers=_headers(**{"X-Tidal-Tenant": "tenant-1"}),
        )

    assert response.status_code == 200
    assert response.json()["id"] == "chatcmpl-api"
    assert response.headers["x-tidal-endpoint"] == "ep-a"
    assert response.headers["x-tidal-model"] == "m1"
    assert response.headers["x-tidal-usage-estimated"] == "false"
    assert calls == ["https://ep-a.example.com/v1/chat/completions"]


@pytest.mark.asyncio
async def test_tenant_header_mismatch_forbidden_with_zero_upstream_calls():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    async with _client(_app(handler)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers=_headers(**{"X-Tidal-Tenant": "tenant-2"}),
        )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "tenant_mismatch"
    assert calls == 0


@pytest.mark.asyncio
async def test_request_body_size_limit():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    body = json.dumps(
        {"model": "m1", "messages": [{"role": "user", "content": "x" * (1024 * 1024)}]}
    )
    async with _client(_app(handler)) as client:
        response = await client.post(
            "/v1/chat/completions", content=body.encode(), headers=_headers()
        )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"


@pytest.mark.asyncio
async def test_chunked_request_body_is_read_with_cap_and_rejected_413():
    """Defect 14: no Content-Length must not allow an unbounded body read."""

    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    class OversizedBody:
        def __init__(self) -> None:
            self.sent = 0

        async def __aiter__(self):
            for _ in range(100):
                self.sent += 1
                yield b"x" * (256 * 1024)

    stream = OversizedBody()
    async with _client(_app(handler)) as client:
        response = await client.post(
            "/v1/chat/completions", content=stream, headers=_headers()
        )
    assert response.status_code == 413
    assert response.json()["error"]["code"] == "request_too_large"
    assert stream.sent <= 6


@pytest.mark.asyncio
async def test_invalid_json_and_invalid_schema():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    async with _client(_app(handler)) as client:
        bad_json = await client.post(
            "/v1/chat/completions", content=b"{nope", headers=_headers()
        )
        bad_schema = await client.post(
            "/v1/chat/completions", json={"model": "m1", "messages": []}, headers=_headers()
        )
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["code"] == "invalid_json"
    assert bad_schema.status_code == 400
    assert bad_schema.json()["error"]["type"] == "invalid_request_error"


@pytest.mark.asyncio
async def test_unknown_model_error_envelope():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    async with _client(_app(handler)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={"model": "nope", "messages": [{"role": "user", "content": "hi"}]},
            headers=_headers(),
        )
    assert response.status_code == 404
    body = response.json()
    assert body["error"]["code"] == "model_not_found"
    assert set(body["error"]) == {"message", "type", "code", "param"}


@pytest.mark.asyncio
async def test_streaming_end_to_end_raw_bytes():
    raw = (
        b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n'
        b'data: {"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}\n\n'
        b"data: [DONE]\n\n"
    )

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            stream=SSEStream([raw[:20], raw[20:]]),
        )

    async with _client(_app(handler)) as client:
        response = await client.post(
            "/v1/chat/completions",
            json={
                "model": "m1",
                "messages": [{"role": "user", "content": "hi"}],
                "stream": True,
            },
            headers=_headers(),
        )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["x-tidal-endpoint"] == "ep-a"
    assert response.headers["cache-control"] == "no-cache"
    assert response.headers["x-accel-buffering"] == "no"
    assert response.content == raw


@pytest.mark.asyncio
async def test_healthz_readyz_and_metrics():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=OK_BODY)

    async with _client(_app(handler)) as client:
        health = await client.get("/healthz")
        ready = await client.get("/readyz")
        await client.post(
            "/v1/chat/completions",
            json={"model": "m1", "messages": [{"role": "user", "content": "hi"}]},
            headers=_headers(),
        )
        metrics = await client.get("/metrics")

    assert health.status_code == 200
    assert ready.status_code == 200
    assert metrics.status_code == 200
    assert b"mgw_requests_total" in metrics.content
    assert b"mgw_tokens_total" in metrics.content


@pytest.mark.asyncio
async def test_readyz_503_lists_missing_key_env_names():
    from services.modelgateway.config import ModelGatewaySettings, load_endpoint_set

    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("no upstream expected")

    settings = ModelGatewaySettings(dev_auth_secret=SECRET)
    es = load_endpoint_set(
        settings,
        environ={},
    )
    # force an explicit keyed endpoint that is disabled
    es = endpoint_set(
        endpoint(
            "keyed",
            models=["m1"],
            api_key_env="TIDAL_UPSTREAM_KEY_MISSING",
            enabled=False,
        )
    )
    app = create_app(
        settings,
        endpoint_set=es,
        usage_repo=None,
        redis=None,
        transport=httpx.MockTransport(handler),
        metrics=GatewayMetrics(),
        rng=FirstChoiceRng(),
    )
    async with _client(app) as client:
        response = await client.get("/readyz")
    assert response.status_code == 503
    assert "TIDAL_UPSTREAM_KEY_MISSING" in response.text


@pytest.mark.asyncio
async def test_mock_mode_readyz_always_ready():
    async def handler(_request: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("mock mode must not use the transport")

    app = _app(handler, settings=service_settings(mock=True))
    async with _client(app) as client:
        response = await client.get("/readyz")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_mock_mode_completion_is_deterministic_and_offline():
    calls = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise AssertionError("mock mode must not use httpx transport")

    app = _app(handler, settings=service_settings(mock=True))
    payload = {"model": "deepseek-v4.1-flash-1017", "messages": [{"role": "user", "content": "hi"}]}
    es = endpoint_set(
        endpoint("deepseek-v4.1-flash-1017", models=["deepseek-v4.1-flash-1017"], mock=True)
    )
    app = create_app(
        service_settings(mock=True),
        endpoint_set=es,
        usage_repo=None,
        redis=None,
        transport=httpx.MockTransport(handler),
        metrics=GatewayMetrics(),
        rng=FirstChoiceRng(),
    )
    async with _client(app) as client:
        first = await client.post("/v1/chat/completions", json=payload, headers=_headers())
        second = await client.post("/v1/chat/completions", json=payload, headers=_headers())
    assert calls == 0
    assert first.json()["id"] == second.json()["id"]
    assert first.json()["id"].startswith("chatcmpl-mock-")