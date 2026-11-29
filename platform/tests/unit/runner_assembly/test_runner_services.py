"""RunnerServices production validation and /readyz dependency table (E4-T7)."""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport

from services.runner.app import (
    RunnerServices,
    create_app,
    validate_production_services,
)
from services.runner.auth import TokenValidator
from tidal.errors import UpstreamError


def _validator() -> TokenValidator:
    return TokenValidator("secret-0123456789abcdef")


def test_legacy_empty_services_still_construct() -> None:
    services = RunnerServices()
    assert services.production is False
    assert services.namespace_pool is None
    assert services.policy_client is None
    assert services.missing_production_dependencies()


def test_production_assembly_with_gaps_fails_closed() -> None:
    services = RunnerServices(production=True)
    with pytest.raises(UpstreamError) as excinfo:
        create_app(services)
    assert "runner_dependency_missing" in str(excinfo.value)
    assert "heartbeat" in str(excinfo.value)
    with pytest.raises(UpstreamError):
        validate_production_services(services)


async def test_readyz_reports_dependency_table() -> None:
    services = RunnerServices(
        ready_dependencies={"pg": True, "redis": False, "kubernetes": True},
        ready_check=lambda: False,
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=create_app(services)), base_url="http://test"
    ) as client:
        response = await client.get("/readyz")
        assert response.status_code == 503
        body = response.json()
        assert body["status"] == "not_ready"
        assert body["dependencies"] == {
            "pg": True,
            "redis": False,
            "kubernetes": True,
        }
        rendered = (await client.get("/metrics")).text
        assert 'runner_ready_dependencies{name="pg"} 1.0' in rendered
        assert 'runner_ready_dependencies{name="redis"} 0.0' in rendered

    healthy = RunnerServices(
        ready_dependencies={"pg": True, "redis": True}, ready_check=lambda: True
    )
    async with httpx.AsyncClient(
        transport=ASGITransport(app=create_app(healthy)), base_url="http://test"
    ) as client:
        response = await client.get("/readyz")
        assert response.status_code == 200
        assert response.json()["status"] == "ok"


async def test_health_and_metrics_unchanged() -> None:
    async with httpx.AsyncClient(
        transport=ASGITransport(app=create_app(RunnerServices())),
        base_url="http://test",
    ) as client:
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        assert (await client.get("/readyz")).status_code == 200
        assert "# HELP" in (await client.get("/metrics")).text


def test_production_services_accept_all_required_fields() -> None:
    # The builder path is covered in test_production_wiring; this asserts the
    # additive contract does not break existing keyword construction.
    services = RunnerServices(
        heartbeat=object(),  # type: ignore[arg-type]
        token_validator=_validator(),
        drain=object(),  # type: ignore[arg-type]
        presign=object(),  # type: ignore[arg-type]
        job_control=object(),  # type: ignore[arg-type]
        task_repo=object(),
        ready_check=lambda: True,
        namespace_pool=object(),
        policy_client=object(),
        production=True,
        ready_dependencies={"pg": True},
    )
    validate_production_services(services)
    assert services.missing_production_dependencies() == ()