"""MCP gateway service: protocol dispatch plus tool pipeline orchestration.

Authorization, pinning, credential injection, proxying, sanitisation and
fail-closed auditing live in ``pipeline.ToolPipeline``.  This module only
handles local MCP methods and tenant/server resolution.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from services.mcpgateway.auth import Principal
from services.mcpgateway.call_audit import CallAuditor
from services.mcpgateway.credentials import CredentialBroker
from services.mcpgateway.errors import FORBIDDEN, METHOD_NOT_FOUND, JsonRpcError, success
from services.mcpgateway.outcomes import GatewayOutcome
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.pipeline import ToolPipeline
from services.mcpgateway.policy import ApprovalVerifier
from services.mcpgateway.policy_gate import ToolPolicyGate
from services.mcpgateway.proxy import UpstreamProxy
from services.mcpgateway.registry import RegistryService
from services.mcpgateway.schemas import McpServer, RpcRequest, TenantGrant
from tidal.errors import NotFound
from tidal.org import PrincipalAttributes

SUPPORTED_PROTOCOL_VERSIONS = ("2026-07-28", "2025-06-18")
LATEST_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
_UNSUPPORTED_PREFIXES = ("resources/", "prompts/", "sampling/", "tasks/")
_LOCAL_METHODS = frozenset({"ping", "initialize", "notifications/initialized"})
_TOOL_METHODS = frozenset({"tools/list", "tools/call"})


class McpGatewayService:
    def __init__(
        self,
        settings,
        registry: RegistryService,
        pinning: PinningService,
        credentials: CredentialBroker,
        proxy: UpstreamProxy,
        audit,
        *,
        limiter=None,
        validator=None,
        verifier: ApprovalVerifier | None = None,
        metrics=None,
        clock=None,
        monotonic=time.monotonic,
        policy_gate: ToolPolicyGate | None = None,
        subject_resolver: Callable[
            [str, str | None, datetime], Awaitable[PrincipalAttributes]
        ]
        | None = None,
    ) -> None:
        self.settings = settings
        self._registry = registry
        self._auditor = CallAuditor(audit, metrics)
        self._pipeline = ToolPipeline(
            settings,
            credentials,
            proxy,
            pinning,
            verifier,
            self._auditor,
            limiter=limiter,
            validator=validator,
            metrics=metrics,
            monotonic=monotonic,
            policy_gate=policy_gate,
            subject_resolver=subject_resolver,
            clock=clock,
        )
        self._metrics = metrics
        self._clock = clock

    # --- entry point --------------------------------------------------------
    async def handle(
        self,
        principal: Principal,
        server_name: str,
        request: RpcRequest,
        *,
        approval_token: str | None = None,
    ) -> GatewayOutcome:
        trace_id = uuid.uuid4().hex
        method = request.method
        if method.startswith(_UNSUPPORTED_PREFIXES) or method not in (
            _LOCAL_METHODS | _TOOL_METHODS
        ):
            raise JsonRpcError(METHOD_NOT_FOUND, f"method {method!r} is not supported")
        server = await self._enabled_server(server_name)
        if method == "ping":
            return GatewayOutcome(body=success(request.request_id, {}))
        if method == "notifications/initialized":
            return GatewayOutcome(status=202, body=None)
        if method == "initialize":
            return GatewayOutcome(
                body=success(request.request_id, self._initialize_result(request.params))
            )
        if method == "tools/list":
            grant = await self._require_grant(principal, server)
            return await self._pipeline.tools_list(
                principal, server, grant, request, trace_id
            )
        grant = await self._grant_or_deny(
            principal, server, str(request.params.get("name") or ""), trace_id
        )
        return await self._pipeline.call(
            principal, server, grant, request, trace_id, approval_token
        )

    @staticmethod
    def _initialize_result(params: dict[str, Any]) -> dict[str, Any]:
        requested = params.get("protocolVersion")
        version = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else LATEST_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "tidal-mcp-gateway", "version": "0.1.0"},
        }

    # --- server / grant resolution -----------------------------------------
    async def _enabled_server(self, server_name: str) -> McpServer:
        try:
            server = await self._registry.server_record(server_name)
        except NotFound:
            raise JsonRpcError(FORBIDDEN, "server is not available") from None
        if not server.enabled:
            raise JsonRpcError(FORBIDDEN, "server is not available")
        return server

    async def _require_grant(self, principal: Principal, server: McpServer) -> TenantGrant:
        grant = await self._registry.grant_record(principal.tenant_id, server.name)
        if (
            grant is None
            or not grant.enabled
            or not server.visible_to(principal.tenant_id)
        ):
            raise JsonRpcError(FORBIDDEN, "tenant is not authorized for this server")
        return grant

    async def _grant_or_deny(
        self, principal: Principal, server: McpServer, tool_name: str, trace_id: str
    ) -> TenantGrant:
        try:
            return await self._require_grant(principal, server)
        except JsonRpcError:
            await self._auditor.deny(
                principal=principal,
                server_name=server.name,
                tool_name=tool_name,
                tool_uid="",
                args_hash="",
                reason="forbidden",
                trace_id=trace_id,
            )
            raise