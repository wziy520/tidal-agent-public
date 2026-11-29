"""PEP-3 is enforced inside the real MCP call path, before credential fetch."""

from __future__ import annotations

from datetime import timedelta

import pytest

from services.mcpgateway.credentials import StaticCredentialBroker, UpstreamCredential
from services.mcpgateway.errors import FORBIDDEN, JsonRpcError
from services.mcpgateway.policy_gate import ToolPolicyGate
from services.policy.client import PolicyClient
from tidal.authz import Decision, Operations

from .common import NOW, principal
from .harness import build_harness


class OperationEngine:
    def __init__(self, denied: set[str]) -> None:
        self.denied = denied
        self.operations: list[str] = []

    async def decide(self, request) -> Decision:  # noqa: ANN001
        self.operations.append(request.operation)
        if request.operation in self.denied:
            return Decision(
                allowed=False,
                policy_id="test.deny",
                reason="project_not_granted",
            )
        return Decision(allowed=True, policy_id="test.allow", reason="allowed")


class TrackingBroker(StaticCredentialBroker):
    def __init__(self) -> None:
        super().__init__(
            {
                ("tenant-1", "github"): UpstreamCredential(
                    {"X-API-Key": "secret"}, NOW + timedelta(seconds=600), "lease-1"
                )
            }
        )
        self.fetches = 0

    async def fetch(self, tenant_id, server_name, auth_type, auth_ref):  # noqa: ANN001
        self.fetches += 1
        return await super().fetch(tenant_id, server_name, auth_type, auth_ref)


def _gate(engine: OperationEngine) -> ToolPolicyGate:
    return ToolPolicyGate(PolicyClient(engine, mode="enforce", cache_ttl_s=0))


async def _call(harness, method="tools/call", params=None):  # noqa: ANN001
    rpc = await harness.rpc(
        method, params or {"name": "search", "arguments": {"q": "flaky"}}
    )
    return await harness.service.handle(principal(), "github", rpc)


async def test_tool_deny_blocks_credential_fetch_and_upstream() -> None:
    engine = OperationEngine({Operations.TOOL_CALL})
    broker = TrackingBroker()
    harness = await build_harness(broker=broker, policy_gate=_gate(engine))
    with pytest.raises(JsonRpcError) as excinfo:
        await _call(harness)
    assert excinfo.value.code == FORBIDDEN
    assert "project_not_granted" in excinfo.value.message
    assert broker.fetches == 0
    assert harness.calls == []
    assert engine.operations == [Operations.TOOL_CALL]


async def test_credential_deny_blocks_fetch_even_when_tool_is_allowed() -> None:
    engine = OperationEngine({Operations.CREDENTIAL_USE})
    broker = TrackingBroker()
    harness = await build_harness(broker=broker, policy_gate=_gate(engine))
    with pytest.raises(JsonRpcError) as excinfo:
        await _call(harness)
    assert excinfo.value.code == FORBIDDEN
    assert broker.fetches == 0
    assert harness.calls == []
    assert engine.operations == [Operations.TOOL_CALL, Operations.CREDENTIAL_USE]


async def test_allow_still_proxies_normally() -> None:
    engine = OperationEngine(set())
    broker = TrackingBroker()
    harness = await build_harness(broker=broker, policy_gate=_gate(engine))
    outcome = await _call(harness)
    assert outcome.status == 200
    assert broker.fetches == 1
    assert len(harness.calls) == 1