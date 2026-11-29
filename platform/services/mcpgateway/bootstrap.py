"""Default component wiring for the MCP gateway (dependency injection roots)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from services.mcpgateway.audit import AuditWriter
from services.mcpgateway.credentials import PGEncryptedBroker, StaticCredentialBroker
from services.mcpgateway.metrics import GatewayMetrics
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.policy import ApprovalVerifier
from services.mcpgateway.policy_gate import ToolPolicyGate
from services.mcpgateway.proxy import UpstreamProxy
from services.mcpgateway.ratelimit import McpRateLimiter
from services.mcpgateway.registry import RegistryService
from services.mcpgateway.repo import (
    MemoryCredentialRepo,
    MemoryGrantRepo,
    MemoryServerRepo,
    MemoryToolVersionRepo,
)
from services.mcpgateway.service import McpGatewayService
from services.mcpgateway.ssrf import SsrfValidator
from services.policy.client import PolicyClient, build_client
from services.policy.subjects import resolve_subject
from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.pg import create_engine, create_session_factory
from tidal.adapters.pg_org import PgOrgDirectory
from tidal.config import TidalSettings
from tidal.org import PrincipalAttributes


@dataclass(frozen=True)
class Built:
    service: McpGatewayService
    owned_client: httpx.AsyncClient | None = None
    resources: tuple[Any, ...] = ()


def build_default_service(
    settings,
    *,
    servers=None,
    grants=None,
    tool_versions=None,
    credential_repo=None,
    credentials=None,
    proxy=None,
    http_client: httpx.AsyncClient | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    redis=None,
    audit_repo=None,
    audit_writer=None,
    metrics=None,
    clock=None,
    validator: SsrfValidator | None = None,
    limiter=None,
    verifier: ApprovalVerifier | None = None,
    policy_client: PolicyClient | None = None,
    policy_gate: ToolPolicyGate | None = None,
    subject_resolver=None,
    policy_directory=None,
) -> Built:
    metrics = metrics or GatewayMetrics()
    servers, grants, tool_versions, validator = _repos(
        servers, grants, tool_versions, validator, settings
    )
    registry, pinning = _core(servers, grants, tool_versions, validator, settings, clock)
    credentials = credentials or _credentials(settings, credential_repo)
    http_client, owned = _http_client(settings, http_client, transport)
    proxy = proxy or UpstreamProxy(
        http_client, settings, metrics, validator=validator
    )
    audit = audit_writer or _audit(settings, audit_repo, clock, metrics)
    limiter = limiter or _limiter(settings, redis, metrics)
    verifier = verifier or ApprovalVerifier(
        secret=settings.dev_auth_secret,
        audience=settings.jwt_aud,
        enable_l3=settings.enable_l3,
    )
    policy_client, policy_gate, subject_resolver, policy_resources = _policy_wiring(
        policy_client,
        policy_gate,
        subject_resolver,
        policy_directory,
        clock,
    )
    service = McpGatewayService(
        settings,
        registry,
        pinning,
        credentials,
        proxy,
        audit,
        limiter=limiter,
        validator=validator,
        verifier=verifier,
        metrics=metrics,
        clock=clock,
        policy_gate=policy_gate,
        subject_resolver=subject_resolver,
    )
    return Built(service, owned, tuple(policy_resources))


def _policy_wiring(  # noqa: ANN001
    policy_client,
    policy_gate,
    subject_resolver,
    policy_directory,
    clock,
):
    """PEP-3 gate plus an org-directory subject resolver (production).

    The policy client defaults to ``TidalSettings.policy_mode`` (enforce).
    Subjects come from PG when available; an unavailable directory makes the
    decision fail closed rather than silently allow.
    """

    resources: list[Any] = []
    if policy_gate is None and policy_client is None:
        policy_client = build_client(TidalSettings(), clock=clock)
    if policy_gate is None and policy_client is not None:
        policy_gate = ToolPolicyGate(policy_client)
    if subject_resolver is None and policy_directory is None:
        pg_dsn = TidalSettings().pg_dsn
        if pg_dsn:
            engine = create_engine(pg_dsn)
            sessions = create_session_factory(engine)
            policy_directory = PgOrgDirectory(sessions, clock=clock)
            resources.append(engine)
    if subject_resolver is None and policy_directory is not None:
        directory = policy_directory

        async def _resolve(uid: str, role: str | None, now) -> PrincipalAttributes:  # noqa: ANN001
            return await resolve_subject(uid, directory=directory, now=now, role=role)

        subject_resolver = _resolve
    return policy_client, policy_gate, subject_resolver, resources


def _core(servers, grants, tool_versions, validator, settings, clock):  # noqa: ANN001
    registry = RegistryService(servers, grants, validator, clock=clock)
    pinning = PinningService(
        servers, tool_versions, clock=clock, rediscover_s=settings.rediscover_s
    )
    return registry, pinning


def _repos(servers, grants, tool_versions, validator, settings):  # noqa: ANN001
    servers = servers or MemoryServerRepo()
    grants = grants or MemoryGrantRepo()
    tool_versions = tool_versions or MemoryToolVersionRepo()
    validator = validator or SsrfValidator(
        host_allowlist=settings.host_allowlist_entries,
        internal_cidrs=settings.internal_cidrs,
        require_allowlist=settings.require_allowlist,
        allow_http=settings.allow_http,
        allowed_ports=settings.allowed_port_numbers,
    )
    return servers, grants, tool_versions, validator


def _credentials(settings, credential_repo):  # noqa: ANN001
    if settings.cred_key:
        return PGEncryptedBroker(
            credential_repo or MemoryCredentialRepo(),
            settings.cred_key,
            ttl_s=settings.cred_ttl_s,
        )
    return StaticCredentialBroker({})


def _egress_proxy(settings) -> httpx.Proxy | None:  # noqa: ANN001
    url = getattr(settings, "egress_proxy_url", "")
    if not url:
        return None
    # CONNECT requests carry no application headers, so the service identity
    # travels as proxy headers and is audited by the egress gateway.
    return httpx.Proxy(
        url,
        headers={
            "X-Tidal-Uid": "service:mcp-gateway",
            "X-Tidal-Tenant-Id": "platform",
        },
    )


def _http_client(settings, http_client, transport):  # noqa: ANN001
    if http_client is not None:
        return http_client, None
    client = httpx.AsyncClient(
        transport=transport,
        timeout=httpx.Timeout(settings.tool_timeout_s),
        trust_env=False,
        follow_redirects=False,
        proxy=_egress_proxy(settings),
    )
    return client, client


def _audit(settings, audit_repo, clock, metrics):  # noqa: ANN001
    return AuditWriter(
        audit_repo or MemoryAuditRepo(),
        fail_mode=settings.audit_fail_mode,
        clock=clock,
        metrics=metrics,
    )


def _limiter(settings, redis, metrics):  # noqa: ANN001
    if redis is None:
        return None
    return McpRateLimiter(
        redis,
        rps=settings.ratelimit_rps,
        burst=settings.ratelimit_burst,
        server_rps=settings.server_ratelimit_rps,
        server_burst=settings.server_ratelimit_burst,
        discovery_rps=settings.discovery_rps,
        discovery_burst=settings.discovery_burst,
        fail_open=settings.ratelimit_fail_open,
        metrics=metrics,
    )