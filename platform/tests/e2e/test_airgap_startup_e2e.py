"""E2E: airgap-mode model gateway startup self-check (fail-closed)."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.modelgateway.config import ModelGatewaySettings
from services.modelgateway.main import create_app
from services.modelgateway.schemas import EndpointConfig, EndpointSet
from tidal.sovereignty import SovereigntyError, default_profile

OFFLINE_ENV = {
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
    "DO_NOT_TRACK": "1",
    "ANONYMIZED_TELEMETRY": "False",
}


def _settings() -> ModelGatewaySettings:
    return ModelGatewaySettings(
        dev_auth_secret="airgap-e2e-secret-0123456789",
        mock=False,
        sovereignty_startup_check=True,
        redis_url="",
    )


def _endpoints(url: str = "https://models.corp.internal/v1") -> EndpointSet:
    return EndpointSet(
        endpoints=(
            EndpointConfig(
                name="internal-models",
                base_url=url,
                models=("m1",),
            ),
        )
    )


def _no_external_dns(_host: str) -> tuple[str, ...]:
    return ()


async def test_airgap_startup_passes_with_internal_endpoint() -> None:
    app = create_app(
        _settings(),
        endpoint_set=_endpoints(),
        sovereignty_profile=default_profile("airgap_a"),
        sovereignty_environ=OFFLINE_ENV,
        sovereignty_resolver=_no_external_dns,
    )
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://gw.test"
    ) as api:
        ready = await api.get("/readyz")
    assert ready.status_code == 200
    assert ready.json()["endpoints"] == ["internal-models"]


async def test_external_endpoint_blocks_startup() -> None:
    app = create_app(
        _settings(),
        endpoint_set=_endpoints("https://api.openai.com/v1"),
        sovereignty_profile=default_profile("airgap_a"),
        sovereignty_environ=OFFLINE_ENV,
        sovereignty_resolver=_no_external_dns,
    )
    with pytest.raises(SovereigntyError):
        async with app.router.lifespan_context(app):
            raise AssertionError("external endpoint must never become ready")


async def test_missing_offline_env_and_external_dns_block_startup() -> None:
    missing_env = create_app(
        _settings(),
        endpoint_set=_endpoints(),
        sovereignty_profile=default_profile("airgap_a"),
        sovereignty_environ={},
        sovereignty_resolver=_no_external_dns,
    )
    with pytest.raises(SovereigntyError):
        async with missing_env.router.lifespan_context(missing_env):
            raise AssertionError("offline env must be enforced")

    dns_leak = create_app(
        _settings(),
        endpoint_set=_endpoints(),
        sovereignty_profile=default_profile("airgap_a"),
        sovereignty_environ=OFFLINE_ENV,
        sovereignty_resolver=lambda _host: ("93.184.216.34",),
    )
    with pytest.raises(SovereigntyError):
        async with dns_leak.router.lifespan_context(dns_leak):
            raise AssertionError("external DNS must fail the airgap check")


async def test_mock_endpoints_are_allowed_in_airgap() -> None:
    endpoints = EndpointSet(
        endpoints=(
            EndpointConfig(
                name="mock",
                base_url="mock://mock",
                models=("m1",),
            ),
        )
    )
    app = create_app(
        ModelGatewaySettings(sovereignty_startup_check=True, redis_url=""),
        endpoint_set=endpoints,
        sovereignty_profile=default_profile("airgap_a"),
        sovereignty_environ=OFFLINE_ENV,
        sovereignty_resolver=_no_external_dns,
    )
    async with app.router.lifespan_context(app), AsyncClient(
        transport=ASGITransport(app=app), base_url="http://gw.test"
    ) as api:
        assert (await api.get("/healthz")).status_code == 200
