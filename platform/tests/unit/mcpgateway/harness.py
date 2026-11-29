"""In-process MCP gateway harness used by integration-style unit tests."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import timedelta

import httpx

from services.mcpgateway.audit import AuditWriter
from services.mcpgateway.config import McpGatewaySettings
from services.mcpgateway.credentials import StaticCredentialBroker, UpstreamCredential
from services.mcpgateway.hashing import schema_hash, tool_uid
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.policy import ApprovalVerifier
from services.mcpgateway.proxy import UpstreamProxy
from services.mcpgateway.ratelimit import McpRateLimiter
from services.mcpgateway.registry import RegistryService
from services.mcpgateway.repo import (
    MemoryGrantRepo,
    MemoryServerRepo,
    MemoryToolVersionRepo,
)
from services.mcpgateway.schemas import GrantUpsert, ToolState, ToolVersion
from services.mcpgateway.service import McpGatewayService
from services.mcpgateway.ssrf import SsrfValidator
from tidal.adapters.memory import MemoryAuditRepo

from .common import (
    AUDIENCE,
    SECRET,
    TOOLS,
    FakeClock,
    RecordingMetrics,
    default_handler,
    public_resolver,
)


@dataclass
class Harness:
    service: object
    registry: object
    pinning: object
    servers: object
    versions: object
    grants: object
    audit_repo: object
    broker: object
    metrics: RecordingMetrics
    clock: FakeClock
    calls: list[dict]
    client: httpx.AsyncClient
    settings: object
    validator: object

    async def rpc(self, method: str, params: dict | None = None, request_id="req-1"):
        from services.mcpgateway.schemas import parse_rpc_request

        payload = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        return parse_rpc_request(json.dumps(payload).encode())


def harness_settings() -> McpGatewaySettings:
    return McpGatewaySettings(
        dev_auth_secret=SECRET,
        require_allowlist=False,
        allow_http=True,
        ratelimit_rps=1000.0,
        ratelimit_burst=10_000,
        server_ratelimit_rps=1000.0,
        server_ratelimit_burst=10_000,
        discovery_rps=1000.0,
        discovery_burst=10_000,
        rediscover_s=300,
        audit_fail_mode="closed",
        timeout_s=2.0,
        tool_timeout_s=2.0,
    )


async def build_harness(
    *,
    handler=None,
    settings=None,
    broker=None,
    redis=None,
    audit_repo=None,
    clock=None,
    tool_allowlist: dict[str, str] | None = None,
    grant_levels: dict[str, str] | None = None,
    server_enabled: bool = True,
    auth_type: str = "api_key",
    visible_tenants: list[str] | None = None,
    approved_tools: list[dict] | None = None,
    seed_tools: bool = True,
    audit_writer=None,
    limiter=None,
    metrics=None,
    policy_gate=None,
    subject_resolver=None,
) -> Harness:
    settings = settings or harness_settings()
    clock = clock or FakeClock()
    metrics = metrics or RecordingMetrics()
    validator = SsrfValidator(
        require_allowlist=False, allow_http=True,
        resolver=public_resolver(), cache_ttl_s=0,
    )
    allowlist = tool_allowlist or {"search": "L1", "create_issue": "L2"}
    servers, versions, grants, registry = await _seed_registry(
        settings, clock, validator, allowlist, grant_levels,
        server_enabled, auth_type, visible_tenants,
    )
    if seed_tools:
        await _seed_tools(
            servers, versions, clock, allowlist,
            approved_tools if approved_tools is not None else TOOLS,
        )
    return _finalize(
        settings=settings, clock=clock, metrics=metrics, validator=validator,
        repos=(servers, versions, grants, registry), handler=handler,
        broker=broker, redis=redis, audit_repo=audit_repo,
        audit_writer=audit_writer, limiter=limiter,
        policy_gate=policy_gate, subject_resolver=subject_resolver,
    )


def _finalize(
    *, settings, clock, metrics, validator, repos, handler, broker, redis,
    audit_repo, audit_writer, limiter, policy_gate=None, subject_resolver=None,
) -> Harness:
    servers, versions, grants, registry = repos
    calls: list[dict] = []
    handler = handler or default_handler(calls)
    client = _client(handler)
    broker = broker or _broker(clock)
    audit_repo = audit_repo or MemoryAuditRepo()
    service, pinning = _service(
        settings, registry, servers, versions, clock, metrics, validator,
        broker, client, audit_repo, audit_writer, limiter, redis,
        policy_gate=policy_gate, subject_resolver=subject_resolver,
    )
    return Harness(
        service=service, registry=registry, pinning=pinning,
        servers=servers, versions=versions, grants=grants,
        audit_repo=audit_repo, broker=broker, metrics=metrics, clock=clock,
        calls=calls, client=client, settings=settings, validator=validator,
    )


async def _seed_registry(
    settings, clock, validator, allowlist, grant_levels,
    server_enabled, auth_type, visible_tenants,
):
    servers = MemoryServerRepo()
    versions = MemoryToolVersionRepo()
    grants = MemoryGrantRepo()
    registry = RegistryService(servers, grants, validator, clock=clock)
    await registry.create(
        {
            "name": "github",
            "base_url": "https://git.example.com/mcp",
            "auth_type": auth_type,
            "auth_ref": "vault://test/github" if auth_type != "none" else None,
            "tool_allowlist": allowlist,
            "visible_tenants": visible_tenants or ["*"],
            "enabled": server_enabled,
        },
        actor="admin-1",
    )
    await registry.set_grant(
        "github",
        GrantUpsert(tenant_id="tenant-1", enabled=True, tool_levels=grant_levels or {}),
        actor="admin-1",
    )
    return servers, versions, grants, registry


async def _seed_tools(servers, versions, clock, allowlist, tools) -> None:
    server = await servers.get("github")
    hashes = dict(server.tool_hashes)
    for tool in tools:
        if tool["name"] not in allowlist or allowlist[tool["name"]] == "L0":
            continue
        s_hash = schema_hash(tool)
        uid = tool_uid("github", tool["name"], s_hash)
        await versions.save(
            ToolVersion(
                server_name="github",
                tool_name=tool["name"],
                tool_uid=uid,
                schema_hash=s_hash,
                schema_doc=tool,
                state=ToolState.ACTIVE,
                approved_by="admin-1",
                approved_at=clock(),
                discovered_at=clock(),
            )
        )
        hashes[tool["name"]] = uid
    await servers.save(
        server.model_copy(
            update={
                "tool_hashes": hashes,
                "version": server.version + 1,
                "updated_at": clock(),
            }
        )
    )


def _client(handler) -> httpx.AsyncClient:  # noqa: ANN001
    return httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(5.0),
        trust_env=False,
        follow_redirects=False,
    )


def _broker(clock) -> StaticCredentialBroker:  # noqa: ANN001
    return StaticCredentialBroker(
        {
            ("tenant-1", "github"): UpstreamCredential(
                {"X-API-Key": "tenant-1-secret"},
                clock() + timedelta(seconds=600),
                "lease-1",
            )
        }
    )


def _service(
    settings, registry, servers, versions, clock, metrics, validator,
    broker, client, audit_repo, audit_writer, limiter, redis,
    policy_gate=None, subject_resolver=None,
) -> tuple[McpGatewayService, PinningService]:
    pinning = PinningService(
        servers, versions, clock=clock, rediscover_s=settings.rediscover_s
    )
    audit = audit_writer or AuditWriter(
        audit_repo, fail_mode=settings.audit_fail_mode, clock=clock, metrics=metrics
    )
    if limiter is None and redis is not None:
        limiter = McpRateLimiter(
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
    service = McpGatewayService(
        settings,
        registry,
        pinning,
        broker,
        UpstreamProxy(client, settings, metrics),
        audit,
        limiter=limiter,
        validator=validator,
        verifier=ApprovalVerifier(
            secret=SECRET, audience=AUDIENCE, enable_l3=settings.enable_l3
        ),
        metrics=metrics,
        clock=clock,
        policy_gate=policy_gate,
        subject_resolver=subject_resolver,
    )
    return service, pinning