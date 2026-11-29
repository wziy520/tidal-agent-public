"""E2-T4: egress gateway HTTP decision endpoint, readiness and metrics."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.egressgateway.config import EgressGatewaySettings
from services.egressgateway.main import create_app
from services.egressgateway.policy import EgressPolicyEngine


class Resolver:
    async def resolve(self, host: str) -> tuple[str, ...]:
        return ("10.20.41.10",) if host == "llm.corp.internal" else ()


class Sink:
    def __init__(self) -> None:
        self.events = []

    async def append(self, event) -> None:
        self.events.append(event)


def build_app(*, ready: bool = True):
    settings = EgressGatewaySettings(
        egress_fqdn_allowlist=".corp.internal",
        egress_allowed_methods="GET,POST",
        egress_allowed_path_prefixes="/v1",
    )
    engine = EgressPolicyEngine(settings, resolver=Resolver(), audit_sink=Sink())
    return create_app(settings=settings, engine=engine, ready=ready)


@pytest.fixture
async def client():
    async with AsyncClient(
        transport=ASGITransport(app=build_app()), base_url="http://egress"
    ) as http:
        yield http


async def test_health_and_readiness(client: AsyncClient) -> None:
    assert (await client.get("/healthz")).status_code == 200
    ready = await client.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["mode"] == "airgap_b"


async def test_not_ready_returns_503() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=build_app(ready=False)), base_url="http://egress"
    ) as http:
        response = await http.get("/readyz")
    assert response.status_code == 503


async def test_check_endpoint_envelope(client: AsyncClient) -> None:
    response = await client.post(
        "/internal/v1/egress/check",
        json={
            "uid": "u-1",
            "tenant_id": "tenant-1",
            "method": "POST",
            "url": "https://llm.corp.internal/v1/chat",
            "body_b64": "aGVsbG8=",
        },
    )
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    assert payload["data"]["allowed"] is True
    assert payload["data"]["reason"] == "allowed"


async def test_check_endpoint_denies_external(client: AsyncClient) -> None:
    response = await client.post(
        "/internal/v1/egress/check",
        json={
            "uid": "u-1",
            "tenant_id": "tenant-1",
            "method": "GET",
            "url": "https://api.openai.com/v1/models",
        },
    )
    assert response.status_code == 403
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"]["code"] == "egress_denied"


async def test_metrics_exposes_denials(client: AsyncClient) -> None:
    await client.post(
        "/internal/v1/egress/check",
        json={
            "uid": "u-1",
            "tenant_id": "tenant-1",
            "method": "GET",
            "url": "https://api.openai.com/v1/models",
        },
    )
    response = await client.get("/metrics")
    assert response.status_code == 200
    assert "egress_denied_total" in response.text
    assert "dns_external_resolution_total" in response.text


async def test_request_validation_rejects_missing_required() -> None:
    async with AsyncClient(
        transport=ASGITransport(app=build_app()), base_url="http://egress"
    ) as http:
        response = await http.post("/internal/v1/egress/check", json={"method": "GET"})
    assert response.status_code == 400
    assert response.json()["success"] is False