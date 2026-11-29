"""Tool pipeline edge paths: params, discovery/call limits and invoke failures."""

from __future__ import annotations

import pytest

from services.mcpgateway.credentials import StaticCredentialBroker
from services.mcpgateway.errors import (
    BLOCKED_DESTINATION,
    CREDENTIAL_UNAVAILABLE,
    FORBIDDEN,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    RATE_LIMITED,
    UPSTREAM_UNAVAILABLE,
    BlockedDestination,
    JsonRpcError,
)
from services.mcpgateway.ratelimit import BucketResult, RateLimitUnavailable
from tidal.authz import Decision
from tidal.principal import build_principal

from .conftest import build_harness, principal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "params",
    [
        {"name": "bad name!", "arguments": {}},
        {"name": "search", "arguments": "not-an-object"},
        {"arguments": {}},
    ],
)
async def test_invalid_call_params_are_rejected(params):
    harness = await build_harness()
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(), "github", await harness.rpc("tools/call", params)
        )
    assert exc.value.code == INVALID_PARAMS


class DiscoveryLimiter:
    def __init__(self, *, result=None, error=None) -> None:
        self._result = result
        self._error = error

    async def check_discovery(self, tenant_id, server, *, now_ms=None):  # noqa: ANN001, ARG002
        if self._error is not None:
            raise self._error
        return self._result

    async def check_call(self, tenant_id, server, *, now_ms=None):  # noqa: ANN001, ARG002
        return BucketResult(True, 100, 0)


class CallLimiter:
    def __init__(self, *, result=None, error=None) -> None:
        self._result = result
        self._error = error

    async def check_discovery(self, tenant_id, server, *, now_ms=None):  # noqa: ANN001, ARG002
        return BucketResult(True, 100, 0)

    async def check_call(self, tenant_id, server, *, now_ms=None):  # noqa: ANN001, ARG002
        if self._error is not None:
            raise self._error
        return self._result


@pytest.mark.asyncio
async def test_discovery_rate_limit_denial_is_structured():
    harness = await build_harness(
        limiter=DiscoveryLimiter(result=BucketResult(False, 0, 250))
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(), "github", await harness.rpc("tools/list")
        )
    assert exc.value.code == RATE_LIMITED
    assert exc.value.data["retry_after_ms"] == 250


@pytest.mark.asyncio
async def test_discovery_rate_limiter_outage_is_structured():
    harness = await build_harness(
        limiter=DiscoveryLimiter(error=RateLimitUnavailable("down"))
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(), "github", await harness.rpc("tools/list")
        )
    assert exc.value.code == INTERNAL_ERROR
    assert exc.value.data["code"] == "RATE_LIMITER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_call_rate_limit_denial_is_audited():
    harness = await build_harness(limiter=CallLimiter(result=BucketResult(False, 0, 500)))
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == RATE_LIMITED
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert any(
        entry.payload.get("deny_reason") == "rate_limited" for entry in entries
    )


@pytest.mark.asyncio
async def test_call_rate_limiter_outage_is_structured():
    harness = await build_harness(
        limiter=CallLimiter(error=RateLimitUnavailable("down"))
    )
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == INTERNAL_ERROR
    assert exc.value.data["code"] == "RATE_LIMITER_UNAVAILABLE"


@pytest.mark.asyncio
async def test_l2_call_without_verifier_is_forbidden():
    harness = await build_harness()
    harness.service._pipeline._verifier = None
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc(
                "tools/call", {"name": "create_issue", "arguments": {"title": "x"}}
            ),
        )
    assert exc.value.code == FORBIDDEN


class RaisingProxy:
    def __init__(self, exc: BaseException) -> None:
        self._exc = exc

    async def list_tools(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("pinning should not rediscover")

    async def call_tool(self, *_args, **_kwargs):
        raise self._exc


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "code", "deny_reason"),
    [
        (TimeoutError(), UPSTREAM_UNAVAILABLE, "upstream_timeout"),
        (BlockedDestination("blocked"), BLOCKED_DESTINATION, "blocked_destination"),
        (JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream failed"), UPSTREAM_UNAVAILABLE, "upstream_unavailable"),
    ],
)
async def test_invoke_failures_are_denied_audited_and_mapped(error, code, deny_reason):
    harness = await build_harness()
    harness.service._pipeline._proxy = RaisingProxy(error)

    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == code

    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert any(
        entry.payload.get("deny_reason") == deny_reason for entry in entries
    )


@pytest.mark.asyncio
async def test_no_auth_server_skips_credential_fetch():
    harness = await build_harness(auth_type="none")
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    assert outcome.body["result"]["structuredContent"]["tool"] == "search"


@pytest.mark.asyncio
async def test_disabled_ssrf_validator_is_tolerated():
    harness = await build_harness()
    harness.service._pipeline._validator = None
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    assert outcome.body["result"]["structuredContent"]["tool"] == "search"


@pytest.mark.asyncio
async def test_credential_failure_without_metrics_still_denies():
    harness = await build_harness(broker=StaticCredentialBroker({}, down=True))
    harness.service._pipeline._metrics = None
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == CREDENTIAL_UNAVAILABLE


class Gate:
    def __init__(self, *, allow_tool: bool = True, allow_credential: bool = True) -> None:
        self.allow_tool = allow_tool
        self.allow_credential = allow_credential
        self.tool_calls: list[dict] = []
        self.credential_calls: list[dict] = []

    async def check_tool(self, **kwargs):
        self.tool_calls.append(kwargs)
        return Decision(allowed=self.allow_tool, reason="test-policy")

    async def check_credential(self, **kwargs):
        self.credential_calls.append(kwargs)
        return Decision(allowed=self.allow_credential, reason="test-policy")


async def _subject_resolver(uid, role, now):
    return build_principal(uid=uid, now=now, role=role)


@pytest.mark.asyncio
async def test_policy_gate_uses_subject_resolver_and_allows_call():
    gate = Gate()
    resolved: list[tuple] = []

    async def resolver(uid, role, now):
        resolved.append((uid, role))
        return await _subject_resolver(uid, role, now)

    harness = await build_harness(policy_gate=gate, subject_resolver=resolver)
    outcome = await harness.service.handle(
        principal(),
        "github",
        await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
    )
    assert outcome.body["result"]["structuredContent"]["tool"] == "search"
    assert resolved == [("u-1", "employee")]
    assert len(gate.tool_calls) == 1
    assert len(gate.credential_calls) == 1


@pytest.mark.asyncio
async def test_policy_gate_tool_denial_is_audited():
    gate = Gate(allow_tool=False)
    harness = await build_harness(policy_gate=gate)
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == FORBIDDEN
    assert "policy denied" in exc.value.message
    entries, _ = await harness.audit_repo.query("tenant-1", 1, 10)
    assert any(
        entry.payload.get("deny_reason") == "policy_denied:test-policy"
        for entry in entries
    )


@pytest.mark.asyncio
async def test_policy_gate_credential_denial_blocks_before_fetch():
    gate = Gate(allow_credential=False)
    harness = await build_harness(policy_gate=gate)
    with pytest.raises(JsonRpcError) as exc:
        await harness.service.handle(
            principal(),
            "github",
            await harness.rpc("tools/call", {"name": "search", "arguments": {"q": "x"}}),
        )
    assert exc.value.code == FORBIDDEN
    assert gate.credential_calls
    assert harness.calls == []