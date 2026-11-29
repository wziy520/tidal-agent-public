"""Tool discovery and call execution pipeline (authorization to audit)."""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from services.mcpgateway.auth import Principal
from services.mcpgateway.call_audit import CallAuditor
from services.mcpgateway.credentials import CredentialBroker
from services.mcpgateway.delivery import ResultDelivery
from services.mcpgateway.errors import (
    BLOCKED_DESTINATION,
    CREDENTIAL_UNAVAILABLE,
    FORBIDDEN,
    INVALID_PARAMS,
    TOOL_NOT_APPROVED,
    TOOL_SCHEMA_CHANGED,
    UPSTREAM_UNAVAILABLE,
    BlockedDestination,
    CredentialUnavailable,
    JsonRpcError,
    rate_limited_error,
    rate_limiter_unavailable,
    success,
)
from services.mcpgateway.hashing import args_hash, normalize_arguments
from services.mcpgateway.outcomes import GatewayOutcome
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.policy import ApprovalVerifier, check_constraints, resolve_level
from services.mcpgateway.policy_gate import ToolPolicyGate
from services.mcpgateway.proxy import ProxyResult, UpstreamProxy
from services.mcpgateway.ratelimit import RateLimitUnavailable
from services.mcpgateway.schemas import (
    LEVELS,
    TOOL_NAME_PATTERN,
    McpServer,
    RpcRequest,
    TenantGrant,
    tool_result_doc,
)
from tidal.org import PrincipalAttributes
from tidal.principal import build_principal

_DENY_REASONS = {
    TOOL_NOT_APPROVED: "tool_not_approved",
    TOOL_SCHEMA_CHANGED: "tool_schema_changed",
    UPSTREAM_UNAVAILABLE: "upstream_unavailable",
}
_TOOL_NAME_RE = re.compile(TOOL_NAME_PATTERN)


class ToolPipeline:
    def __init__(
        self,
        settings,
        credentials: CredentialBroker,
        proxy: UpstreamProxy,
        pinning: PinningService,
        verifier: ApprovalVerifier | None,
        auditor: CallAuditor,
        *,
        limiter=None,
        validator=None,
        metrics=None,
        monotonic=time.monotonic,
        policy_gate: ToolPolicyGate | None = None,
        subject_resolver: Callable[
            [str, str | None, datetime], Awaitable[PrincipalAttributes]
        ]
        | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._settings = settings
        self._credentials = credentials
        self._proxy = proxy
        self._pinning = pinning
        self._verifier = verifier
        self._auditor = auditor
        self._limiter = limiter
        self._validator = validator
        self._metrics = metrics
        self._monotonic = monotonic
        self._policy_gate = policy_gate
        self._subject_resolver = subject_resolver
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._delivery = ResultDelivery(settings, auditor, metrics)

    # --- tools/list ---------------------------------------------------------
    async def tools_list(
        self,
        principal: Principal,
        server: McpServer,
        grant: TenantGrant,
        request: RpcRequest,
        trace_id: str,
    ) -> GatewayOutcome:
        await self._discovery_rate_limit(principal, server)
        # Re-validate the destination on every discovery: registration-time
        # checks cannot cover DNS rebinding or later config changes.
        await self._ssrf_check(principal, server, "", trace_id)
        try:
            credential_headers = await self._credential_headers(principal, server)
        except CredentialUnavailable:
            raise JsonRpcError(
                CREDENTIAL_UNAVAILABLE, "credential unavailable"
            ) from None

        async def list_fn(srv: McpServer) -> list[dict]:
            return await self._proxy.list_tools(srv, credential_headers, trace_id=trace_id)

        active = await self._pinning.ensure_fresh(server, list_fn)
        tools = [
            tool_result_doc(version)
            for version in active
            if resolve_level(
                server.tool_allowlist, grant.tool_levels, version.tool_name
            ).allowed
        ]
        await self._auditor.record_list(
            principal=principal,
            server_name=server.name,
            tool_count=len(tools),
            trace_id=trace_id,
        )
        return GatewayOutcome(body=success(request.request_id, {"tools": tools}))

    async def _discovery_rate_limit(
        self, principal: Principal, server: McpServer
    ) -> None:
        if self._limiter is None:
            return
        try:
            result = await self._limiter.check_discovery(
                principal.tenant_id, server.name
            )
        except RateLimitUnavailable:
            raise rate_limiter_unavailable() from None
        if not result.allowed:
            raise rate_limited_error(result.retry_after_ms)

    # --- tools/call ---------------------------------------------------------
    async def call(
        self,
        principal: Principal,
        server: McpServer,
        grant: TenantGrant,
        request: RpcRequest,
        trace_id: str,
        approval_token: str | None,
    ) -> GatewayOutcome:
        tool_name, arguments = self._call_params(request)
        decision = resolve_level(server.tool_allowlist, grant.tool_levels, tool_name)
        if not decision.allowed:
            await self._deny(
                principal, server, tool_name, "", "", "tool_forbidden", trace_id
            )
            raise JsonRpcError(FORBIDDEN, f"tool {tool_name!r} is not allowed")
        # Call-level rate limiting runs before credential fetch, DNS checks and
        # implicit upstream discovery: an over-quota tenant consumes nothing.
        await self._enforce_rate_limit(
            principal, server, tool_name, "", "", trace_id
        )
        await self._ssrf_check(principal, server, tool_name, trace_id)
        credential_headers, version, normalized, ahash = await self._prepare(
            principal, server, tool_name, arguments, trace_id, approval_token,
            required_level=decision.level,
        )
        started = self._monotonic()
        proxy_result = await self._invoke(
            principal, server, tool_name, version.tool_uid, ahash,
            credential_headers, normalized, trace_id,
        )
        return await self._delivery.deliver(
            principal=principal,
            server=server,
            tool_name=tool_name,
            tool_uid=version.tool_uid,
            ahash=ahash,
            request_id=request.request_id,
            trace_id=trace_id,
            proxy_result=proxy_result,
            latency_ms=int((self._monotonic() - started) * 1000),
            deny=lambda reason: self._deny(
                principal, server, tool_name, version.tool_uid, ahash, reason, trace_id
            ),
        )

    async def _prepare(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        arguments: dict[str, Any],
        trace_id: str,
        approval_token: str | None,
        *,
        required_level: str = "L1",
    ):
        """Policy (PEP-3), credential fetch, pinning and approvals."""

        await self._authorize_policy(principal, server, tool_name, trace_id)
        # Implicit rediscovery inside a call consumes the discovery bucket too.
        if await self._pinning.discovery_due(server):
            await self._discovery_rate_limit(principal, server)
        credential_headers = await self._credential_or_deny(
            principal, server, tool_name, trace_id
        )
        version = await self._pinned_version(
            principal, server, tool_name, credential_headers, trace_id
        )
        normalized = normalize_arguments(arguments)
        ahash = args_hash(normalized)
        await self._guard_arguments(
            principal, server, tool_name, version.tool_uid, normalized, ahash,
            trace_id, approval_token, required_level=required_level,
        )
        return credential_headers, version, normalized, ahash

    async def _authorize_policy(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        trace_id: str,
    ) -> None:
        """PEP-3 tool + credential decision *before* any credential fetch."""

        if self._policy_gate is None:
            return
        now = self._clock()
        if self._subject_resolver is not None:
            subject = await self._subject_resolver(
                principal.uid, principal.role, now
            )
        else:
            subject = build_principal(
                uid=principal.uid, now=now, role=principal.role
            )
        tool = f"{server.name}:{tool_name}"
        tool_decision = await self._policy_gate.check_tool(
            subject=subject, tool=tool, now=now
        )
        if not tool_decision.allowed:
            await self._deny_policy(
                principal, server, tool_name, tool_decision.reason, trace_id
            )
        credential_decision = await self._policy_gate.check_credential(
            subject=subject, tool=tool, now=now
        )
        if not credential_decision.allowed:
            await self._deny_policy(
                principal,
                server,
                tool_name,
                credential_decision.reason,
                trace_id,
            )

    async def _deny_policy(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        reason: str,
        trace_id: str,
    ) -> None:
        await self._deny(
            principal, server, tool_name, "", "", f"policy_denied:{reason}", trace_id
        )
        raise JsonRpcError(FORBIDDEN, f"policy denied: {reason}")

    @staticmethod
    def _call_params(request: RpcRequest) -> tuple[str, dict[str, Any]]:
        tool_name = request.params.get("name")
        arguments = request.params.get("arguments", {})
        if not isinstance(tool_name, str) or _TOOL_NAME_RE.match(tool_name) is None:
            raise JsonRpcError(INVALID_PARAMS, "params.name is invalid")
        if not isinstance(arguments, dict):
            raise JsonRpcError(INVALID_PARAMS, "params.arguments must be an object")
        return tool_name, arguments

    async def _guard_arguments(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        normalized: dict[str, Any],
        ahash: str,
        trace_id: str,
        approval_token: str | None,
        *,
        required_level: str = "L1",
    ) -> None:
        constraint = check_constraints(
            server.param_constraints.get(tool_name, []), normalized
        )
        if constraint is not None:
            await self._deny(
                principal, server, tool_name, tool_uid, ahash,
                "constraint_violation", trace_id,
            )
            raise JsonRpcError(FORBIDDEN, constraint)
        # Approval follows the *effective* level after tenant grant downgrades,
        # not the server's inherent allowlist level (spec 2.4).
        try:
            required_level_index = LEVELS.index(required_level)
        except ValueError:
            required_level_index = 0
        if required_level_index < 2:
            return
        if self._verifier is None:
            raise JsonRpcError(FORBIDDEN, "approval verifier is not configured")
        try:
            self._verifier.verify(
                approval_token,
                tool_uid=tool_uid,
                args_hash=ahash,
                required_level=required_level_index,
                expected_subject=principal.uid,
            )
        except JsonRpcError:
            await self._deny(
                principal, server, tool_name, tool_uid, ahash,
                "approval_required", trace_id,
            )
            raise

    async def _enforce_rate_limit(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        ahash: str,
        trace_id: str,
    ) -> None:
        if self._limiter is None:
            return
        try:
            rate = await self._limiter.check_call(principal.tenant_id, server.name)
        except RateLimitUnavailable:
            raise rate_limiter_unavailable() from None
        if rate.allowed:
            return
        await self._deny(
            principal, server, tool_name, tool_uid, ahash, "rate_limited", trace_id
        )
        raise rate_limited_error(rate.retry_after_ms)

    async def _invoke(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        ahash: str,
        credential_headers: dict[str, str],
        normalized: dict[str, Any],
        trace_id: str,
    ) -> ProxyResult:
        try:
            return await asyncio.wait_for(
                self._proxy.call_tool(
                    server, credential_headers, tool_name, normalized, trace_id=trace_id
                ),
                timeout=self._settings.tool_timeout_s,
            )
        except TimeoutError:
            await self._deny(
                principal, server, tool_name, tool_uid, ahash, "upstream_timeout", trace_id
            )
            raise JsonRpcError(UPSTREAM_UNAVAILABLE, "upstream timed out") from None
        except BlockedDestination:
            await self._deny(
                principal, server, tool_name, tool_uid, ahash,
                "blocked_destination", trace_id,
            )
            raise JsonRpcError(BLOCKED_DESTINATION, "destination blocked") from None
        except JsonRpcError as exc:
            await self._deny(
                principal, server, tool_name, tool_uid, ahash,
                _DENY_REASONS.get(exc.code, "upstream_error"), trace_id,
            )
            raise

    # --- credential / pinning / SSRF ---------------------------------------
    async def _ssrf_check(
        self, principal: Principal, server: McpServer, tool_name: str, trace_id: str
    ) -> None:
        if self._validator is None:
            return
        try:
            await self._validator.validate(server.base_url)
        except BlockedDestination:
            await self._deny(
                principal, server, tool_name, "", "", "blocked_destination", trace_id
            )
            raise JsonRpcError(BLOCKED_DESTINATION, "destination blocked") from None

    async def _credential_headers(
        self, principal: Principal, server: McpServer
    ) -> dict[str, str]:
        # Identity headers are derived only from the verified inbound principal;
        # sandbox-supplied X-Tidal-* headers never reach the upstream adapter.
        identity = {
            "X-Tidal-Tenant": principal.tenant_id,
            "X-Tidal-Uid": principal.uid,
        }
        if principal.task_id:
            identity["X-Tidal-Task"] = principal.task_id
        if server.auth_type == "none" and not server.auth_ref:
            return identity
        try:
            credential = await self._credentials.fetch(
                principal.tenant_id, server.name, server.auth_type, server.auth_ref
            )
        except CredentialUnavailable:
            self._metric("credential_failure", server.name)
            raise
        return {**identity, **dict(credential.headers)}

    async def _credential_or_deny(
        self, principal: Principal, server: McpServer, tool_name: str, trace_id: str
    ) -> dict[str, str]:
        try:
            return await self._credential_headers(principal, server)
        except CredentialUnavailable:
            await self._deny(
                principal, server, tool_name, "", "", "credential_unavailable", trace_id
            )
            raise JsonRpcError(CREDENTIAL_UNAVAILABLE, "credential unavailable") from None

    async def _pinned_version(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        credential_headers: dict[str, str],
        trace_id: str,
    ):
        async def list_fn(srv: McpServer) -> list[dict]:
            return await self._proxy.list_tools(srv, credential_headers, trace_id=trace_id)

        try:
            await self._pinning.ensure_fresh(server, list_fn)
            return await self._pinning.verify_call(server, tool_name)
        except JsonRpcError as exc:
            if exc.code == TOOL_SCHEMA_CHANGED:
                self._metric("schema_frozen", server.name)
            await self._deny(
                principal, server, tool_name, "", "",
                _DENY_REASONS.get(exc.code, "tool_not_available"), trace_id,
            )
            raise

    # --- shared helpers -----------------------------------------------------
    async def _deny(
        self,
        principal: Principal,
        server: McpServer,
        tool_name: str,
        tool_uid: str,
        ahash: str,
        reason: str,
        trace_id: str,
    ) -> None:
        await self._auditor.deny(
            principal=principal,
            server_name=server.name,
            tool_name=tool_name,
            tool_uid=tool_uid,
            args_hash=ahash,
            reason=reason,
            trace_id=trace_id,
        )

    def _metric(self, name: str, *args) -> None:
        if self._metrics is None:
            return
        method = getattr(self._metrics, name, None)
        if method is not None:
            method(*args)