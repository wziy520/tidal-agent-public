"""Iter4-A1: MCP gateway and distributor outbound clients use the egress proxy."""

from __future__ import annotations

from types import SimpleNamespace

from services.distributor import gitproxy
from services.distributor.config import DistributorSettings
from services.mcpgateway import bootstrap
from services.mcpgateway.config import McpGatewaySettings


def test_mcp_gateway_client_is_constructed_with_proxy(monkeypatch) -> None:
    captured: dict = {}

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", FakeClient)
    settings = SimpleNamespace(
        tool_timeout_s=30.0,
        egress_proxy_url="http://egress-gateway.tidal-system:8443",
    )
    client, owned = bootstrap._http_client(settings, None, None)
    assert isinstance(client, FakeClient)
    assert owned is client
    proxy = captured["proxy"]
    assert proxy.url == "http://egress-gateway.tidal-system:8443"
    assert proxy.headers["X-Tidal-Uid"] == "service:mcp-gateway"
    assert proxy.headers["X-Tidal-Tenant-Id"] == "platform"
    assert captured["trust_env"] is False


def test_mcp_gateway_client_without_proxy(monkeypatch) -> None:
    captured: dict = {}

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)

    monkeypatch.setattr(bootstrap.httpx, "AsyncClient", FakeClient)
    settings = SimpleNamespace(tool_timeout_s=30.0, egress_proxy_url="")
    bootstrap._http_client(settings, None, None)
    assert captured["proxy"] is None


def test_distributor_git_client_is_constructed_with_proxy(monkeypatch) -> None:
    captured: dict = {}

    class FakeClient:
        def __init__(self, **kwargs) -> None:
            captured.update(kwargs)
            self.closed = False

        async def aclose(self) -> None:
            self.closed = True

    monkeypatch.setattr(gitproxy.httpx, "AsyncClient", FakeClient)
    gitproxy.HttpGitHost(
        "https://git.internal",
        timeout_s=10.0,
        proxy="http://egress-gateway.tidal-system:8443",
    )
    proxy = captured["proxy"]
    assert proxy.url == "http://egress-gateway.tidal-system:8443"
    assert proxy.headers["X-Tidal-Uid"] == "service:distributor"
    assert proxy.headers["X-Tidal-Tenant-Id"] == "platform"
    assert captured["trust_env"] is False


def test_distributor_settings_expose_egress_proxy() -> None:
    settings = DistributorSettings(
        egress_proxy_url="http://egress-gateway.tidal-system:8443"
    )
    assert settings.egress_proxy_url.endswith(":8443")
    assert McpGatewaySettings().egress_proxy_url == ""