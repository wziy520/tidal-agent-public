"""Policy service HTTP contract: decide, explain, readiness and metrics."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from services.policy.client import PolicyClient
from services.policy.main import create_app
from services.policy.metrics import PolicyMetrics
from services.policy.pdp import OpaStylePDP
from services.policy.routes import create_router
from services.policy.settings import PolicySettings
from tests.conftest import FIXED_NOW
from tests.unit.policy.conftest import make_request
from tidal.authz import Operations
from tidal.org import DataLevel


class FailingEngine:
    async def decide(self, req):
        raise RuntimeError("opa down")


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


@pytest.mark.asyncio
async def test_decide_and_explain_and_metrics():
    metrics = PolicyMetrics()
    client = PolicyClient(OpaStylePDP(), mode="enforce", clock=lambda: FIXED_NOW)
    app = create_app(
        PolicySettings(policy_mode="enforce"), client=client, metrics=metrics
    )
    payload = make_request(Operations.TASK_SUBMIT).model_dump(mode="json")
    async with _client(app) as http:
        decided = await http.post("/internal/v1/policy/decide", json=payload)
        assert decided.status_code == 200
        body = decided.json()
        assert body["success"] is True
        assert body["data"]["allowed"] is True
        explained = await http.post(
            "/api/v1/policy/explain",
            json=make_request(
                Operations.TASK_SUBMIT,
                resource={"data_level": DataLevel.L4},
            ).model_dump(mode="json"),
        )
        assert explained.status_code == 200
        explanation = explained.json()["data"]
        assert explanation["allowed"] is False
        assert explanation["missing_attributes"] == ["clearance"]
        assert "CN" not in explained.text
        health = await http.get("/healthz")
        assert health.status_code == 200
        ready = await http.get("/readyz")
        assert ready.status_code == 200
        scrape = await http.get("/metrics")
        assert b"policy_decisions_total" in scrape.content


@pytest.mark.asyncio
async def test_readiness_failure_returns_503():
    app = FastAPI()
    app.include_router(
        create_router(
            PolicyClient(OpaStylePDP(), mode="enforce"),
            ready=lambda: False,
        )
    )
    async with _client(app) as http:
        response = await http.get("/readyz")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "POLICY_NOT_READY"


@pytest.mark.asyncio
async def test_service_token_guard():
    app = FastAPI()
    app.include_router(
        create_router(
            PolicyClient(OpaStylePDP(), mode="enforce"),
            service_token="secret",
        )
    )
    payload = make_request(Operations.TASK_SUBMIT).model_dump(mode="json")
    async with _client(app) as http:
        denied = await http.post("/internal/v1/policy/decide", json=payload)
        assert denied.status_code == 401
        allowed = await http.post(
            "/internal/v1/policy/decide",
            json=payload,
            headers={"X-Tidal-Service-Token": "secret"},
        )
        assert allowed.status_code == 200


@pytest.mark.asyncio
async def test_unavailable_engine_returns_deny_decision():
    metrics = PolicyMetrics()
    client = PolicyClient(FailingEngine(), mode="enforce")
    app = create_app(
        PolicySettings(policy_mode="enforce"), client=client, metrics=metrics
    )
    payload = make_request(Operations.TASK_SUBMIT).model_dump(mode="json")
    async with _client(app) as http:
        response = await http.post("/internal/v1/policy/decide", json=payload)
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["allowed"] is False
    assert data["reason"] == "policy_unavailable"