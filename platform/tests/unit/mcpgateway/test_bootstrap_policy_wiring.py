"""Production MCP wiring always attaches the PEP-3 gate (enforce default)."""

from __future__ import annotations

from services.mcpgateway.bootstrap import _policy_wiring
from services.mcpgateway.policy_gate import ToolPolicyGate
from services.policy.client import PolicyClient
from tests.conftest import FIXED_NOW
from tidal.authz import Decision


class Engine:
    async def decide(self, request) -> Decision:  # noqa: ANN001, ARG002
        return Decision(allowed=True, policy_id="test", reason="allowed")


async def test_policy_client_gets_a_gate_and_subject_resolver() -> None:
    client = PolicyClient(Engine(), mode="enforce", cache_ttl_s=0)
    policy_client, gate, resolver, resources = _policy_wiring(
        client, None, None, None, lambda: FIXED_NOW
    )
    assert policy_client is client
    assert isinstance(gate, ToolPolicyGate)
    assert resolver is not None
    for resource in resources:
        await resource.dispose()


async def test_explicit_gate_is_not_replaced() -> None:
    client = PolicyClient(Engine(), mode="enforce", cache_ttl_s=0)
    gate = ToolPolicyGate(client)
    policy_client, returned, resolver, resources = _policy_wiring(
        None, gate, None, None, lambda: FIXED_NOW
    )
    assert returned is gate
    assert policy_client is None
    assert resolver is not None
    for resource in resources:
        await resource.dispose()