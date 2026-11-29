"""T11-03: gateway-only clients, no credentials, artifact guards."""

from __future__ import annotations

import json

import httpx
import pytest
from tidal_runtime.clients.artifacts import ArtifactStore
from tidal_runtime.clients.llm import LLMClient
from tidal_runtime.clients.mcp import MCPClient
from tidal_runtime.clients.objects import InMemoryObjectStore
from tidal_runtime.errors import FatalError

from tests.unit.runtime.conftest import NOW, make_ctx, make_spec, make_store
from tidal.models import TaskType


def _mock_client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_llm_uses_gateway_alias_only() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={
                "model": "m",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"total_tokens": 5},
            },
        )

    client = _mock_client(handler)
    llm = LLMClient(
        "http://model-gateway:8443",
        lambda: "task-token",
        allowed_models=("m",),
        client=client,
    )
    response = await llm.chat([{"role": "user", "content": "hi"}], model="m")
    assert response.content == "ok"
    assert response.usage.total_tokens == 5
    request = seen[0]
    assert str(request.url) == "http://model-gateway:8443/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer task-token"
    assert json.loads(request.content)["model"] == "m"


async def test_llm_rejects_url_and_unknown_alias() -> None:
    llm = LLMClient(
        "http://model-gateway:8443",
        lambda: None,
        allowed_models=("m",),
        client=_mock_client(lambda request: httpx.Response(500)),
    )
    with pytest.raises(FatalError):
        await llm.chat([], model="http://evil/v1")
    with pytest.raises(FatalError):
        await llm.chat([], model="unknown-alias")


async def test_llm_retries_5xx() -> None:
    responses = [httpx.Response(503), httpx.Response(200, json={
        "choices": [{"message": {"content": "ok"}}],
    })]
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    def handler(_request: httpx.Request) -> httpx.Response:
        return responses.pop(0)

    llm = LLMClient(
        "http://gw",
        lambda: None,
        client=_mock_client(handler),
        sleep=fake_sleep,
    )
    assert (await llm.chat([], model="m")).content == "ok"
    assert sleeps == [0.2]


async def test_mcp_no_credentials_and_allowlist() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "result": {"ok": True}})

    mcp = MCPClient(
        "http://mcp-gateway:8443",
        lambda: "task-token",
        allowed_tools={"read_logs"},
        client=_mock_client(handler),
    )
    result = await mcp.call("platform", "read_logs", {"q": "x"})
    assert result == {"ok": True}
    request = seen[0]
    assert str(request.url) == "http://mcp-gateway:8443/mcp/platform"
    assert request.headers["authorization"] == "Bearer task-token"
    assert "x-api-key" not in request.headers
    assert "cookie" not in request.headers
    with pytest.raises(FatalError):
        await mcp.call("platform", "write_db", {})


async def test_artifacts_presign_prefix_enforced() -> None:
    store = InMemoryObjectStore(root_uri="s3://tidal-artifacts/10086/task/")
    artifacts = ArtifactStore(
        store, task_id="task", tenant_id="10086", max_file_bytes=10, clock=lambda: NOW
    )
    uri = await artifacts.put("fix.patch", b"tiny")
    assert uri.endswith("artifacts/fix.patch")
    with pytest.raises(FatalError):
        await artifacts.put("../escape", b"x")
    with pytest.raises(FatalError):
        await artifacts.put("big.bin", b"x" * 11)
    manifest_uri = await artifacts.write_manifest("code_dev")
    assert manifest_uri.endswith("artifacts/manifest.json")
    assert len(artifacts.files) == 1


async def test_context_has_no_long_lived_credentials() -> None:
    spec = make_spec(TaskType.CODE_DEV, {"targets": ["a.py"], "repo": {"url": "s3://x"}})
    ctx = make_ctx(spec, store=make_store(spec))
    forbidden = {"api_key", "secret", "password", "credential"}
    for name, _value in vars(ctx).items():
        assert not any(token in name.lower() for token in forbidden)
    for name in vars(ctx.llm):
        assert not any(token in name.lower() for token in forbidden)


async def test_checkpoint_roundtrip(ctx) -> None:
    uri = await ctx.checkpoint(4, {"cursor": 4})
    assert uri.endswith("checkpoints/step-0004.json")
    checkpoint = await ctx.resume()
    assert checkpoint is not None
    assert checkpoint.data["cursor"] == 4
    assert checkpoint.handler == "code_dev"
    assert checkpoint.input_hash == ctx.task.input_hash