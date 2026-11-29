"""Runner HTTP JobLauncher boundary (launch/cancel/signal_drain)."""

from __future__ import annotations

import json

import httpx
import pytest

from services.scheduler.launcher import RunnerJobLauncher
from tests.conftest import make_task, make_tenant
from tidal.errors import UpstreamError


def client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://runner"
    )


async def test_launch__returns_job_name_and_sends_task_and_tenant() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "method": request.method,
                "path": request.url.path,
                "body": json.loads(request.content),
            }
        )
        return httpx.Response(
            201, json={"success": True, "data": {"job_name": "tidal-aaaaaaaa"}}
        )

    http = client(handler)
    launcher = RunnerJobLauncher("http://runner", client=http)
    task = make_task(id="a" * 32)
    tenant = make_tenant()
    assert await launcher.launch(task, tenant) == "tidal-aaaaaaaa"
    assert seen[0]["method"] == "POST"
    assert seen[0]["path"] == "/internal/v1/jobs"
    assert seen[0]["body"]["task"]["id"] == task.id
    assert seen[0]["body"]["tenant"]["id"] == tenant.id
    assert seen[0]["body"]["tenant"]["namespace"] == tenant.namespace


async def test_launch__conflict_is_idempotent_success() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"detail": "exists"})

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    task = make_task(id="b" * 32)
    assert await launcher.launch(task, make_tenant()) == "tidal-bbbbbbbb"


async def test_launch__server_error__upstream_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    with pytest.raises(UpstreamError):
        await launcher.launch(make_task(), make_tenant())


async def test_launch__not_found__upstream_error_and_rollback_signal() -> None:
    """A missing runner route must not be mistaken for a successful launch."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    with pytest.raises(UpstreamError):
        await launcher.launch(make_task(), make_tenant())


async def test_cancel_and_drain__post_contract_paths() -> None:
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(200, json={"success": True, "data": {}})

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    await launcher.cancel("tidal-a")
    await launcher.signal_drain("tidal-a")
    assert calls == [
        ("POST", "/internal/v1/jobs/tidal-a/cancel"),
        ("POST", "/internal/v1/jobs/tidal-a/drain"),
    ]


async def test_cancel_and_drain__already_gone_confirmation_is_ok() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"success": True, "data": {"job_name": "tidal-gone", "already_gone": True}},
        )

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    await launcher.cancel("tidal-gone")
    await launcher.signal_drain("tidal-gone")


async def test_cancel__unconfirmed_404_is_error() -> None:
    """Only runner-confirmed ``already_gone`` may suppress a missing Job."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not Found"})

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    with pytest.raises(UpstreamError):
        await launcher.cancel("tidal-gone")
    with pytest.raises(UpstreamError):
        await launcher.signal_drain("tidal-gone")


async def test_launch__non_json_response__fallback_name() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not json")

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    task = make_task(id="c" * 32)
    assert await launcher.launch(task, make_tenant()) == "tidal-cccccccc"


async def test_request__transport_error__upstream_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    launcher = RunnerJobLauncher("http://runner", client=client(handler))
    with pytest.raises(UpstreamError):
        await launcher.signal_drain("tidal-a")


async def test_auth__token_and_provider_are_forwarded() -> None:
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200, json={"data": {"job_name": "tidal-a"}})

    static = RunnerJobLauncher("http://runner", client=client(handler), token="svc-1")
    await static.launch(make_task(), make_tenant())
    dynamic = RunnerJobLauncher(
        "http://runner",
        client=client(handler),
        token_provider=lambda: "svc-2",
    )
    await dynamic.cancel("tidal-a")
    assert seen == ["Bearer svc-1", "Bearer svc-2"]


async def test_aclose__owned_client_closes() -> None:
    launcher = RunnerJobLauncher("http://runner")
    await launcher.aclose()