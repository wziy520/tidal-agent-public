"""OPA adapter mapping and fail-closed transport behaviour."""

from __future__ import annotations

import httpx
import pytest

from services.policy.opa import (
    REGO_SOURCE,
    OpaHttpEngine,
    from_opa_result,
    to_opa_input,
)
from tests.unit.policy.conftest import make_request
from tidal.authz import Operations, PolicyUnavailableError


def test_to_opa_input__excludes_request_id():
    payload = to_opa_input(make_request(Operations.TASK_SUBMIT))
    assert "request_id" not in payload
    assert payload["operation"] == "task.submit"
    assert payload["subject"]["uid"] == "u-1"
    assert payload["resource"]["kind"] == "task"
    assert payload["context"]["window_open"] is True


def test_from_opa_result__maps_allow_and_deny():
    allow = from_opa_result(
        {
            "result": {
                "allow": True,
                "policy_id": "default.allow",
                "obligations": ["audit:submit"],
            }
        },
        policy_version="v9",
    )
    assert allow.allowed
    assert allow.policy_version == "v9"
    assert allow.obligations == ("audit:submit",)
    deny = from_opa_result(
        {
            "result": {
                "allowed": False,
                "policy_id": "hard.clearance",
                "reason": "clearance_insufficient",
                "hard_deny": True,
            }
        }
    )
    assert not deny.allowed
    assert deny.hard_deny
    assert deny.reason == "clearance_insufficient"
    empty = from_opa_result({})
    assert not empty.allowed
    assert empty.reason == "default_deny"


@pytest.mark.asyncio
async def test_opa_engine__success_and_fail_closed():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/data/tidal/authz/decision"
        return httpx.Response(
            200,
            json={"result": {"allow": True, "policy_id": "default.allow"}},
        )

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        engine = OpaHttpEngine("http://opa:8181", http=http)
        decision = await engine.decide(make_request(Operations.TASK_SUBMIT))
    assert decision.allowed


@pytest.mark.asyncio
async def test_opa_engine__transport_failure_raises_unavailable():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="boom")

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as http:
        engine = OpaHttpEngine("http://opa:8181", http=http)
        with pytest.raises(PolicyUnavailableError):
            await engine.decide(make_request(Operations.TASK_SUBMIT))


def test_rego_source_contains_hard_invariants():
    assert "default allow := false" in REGO_SOURCE
    assert "hard_blocked" in REGO_SOURCE
    assert "export_controlled" in REGO_SOURCE
    assert "task.schedule" in REGO_SOURCE