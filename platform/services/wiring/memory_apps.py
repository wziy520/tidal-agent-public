"""App/port factories used by the in-process memory stack.

Kept separate from :mod:`services.wiring.memory_stack` so the composition root
stays small and each factory can be unit tested or reused by other dev stacks.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from services.apiserver.app import create_app as create_api_app
from services.apiserver.repository.distributions import (
    DistributionStore,
    MemoryDistributionRepo,
)
from services.apiserver.repository.memory import (
    MemoryCache,
    MemoryIdempotencyRepo,
    MemoryOutboxRepo,
    MemoryReadiness,
    MemoryTemplateRepo,
    MemoryTenantMetaRepo,
    make_transaction,
)
from services.apiserver.repository.notifications import (
    MemoryNotificationPreferenceRepo,
    NotificationPreferenceStore,
)
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.repository.settlements import (
    MemorySettlementRepo,
    SettlementStore,
)
from services.apiserver.services.settlement_service import pricing_from
from services.apiserver.settings import APISettings
from services.mcpgateway.config import McpGatewaySettings
from services.mcpgateway.main import create_app as create_mcp_app
from services.mcpgateway.pinning import PinningService
from services.mcpgateway.registry import RegistryService
from services.mcpgateway.repo import (
    MemoryGrantRepo,
    MemoryServerRepo,
    MemoryToolVersionRepo,
)
from services.mcpgateway.ssrf import SsrfValidator
from services.modelgateway.config import ModelGatewaySettings
from services.modelgateway.main import create_app as create_model_app
from services.runner.app import RunnerServices
from services.runner.app import create_app as create_runner_app
from services.runner.auth import TokenValidator
from services.runner.drain import DrainController
from services.runner.heartbeat import HeartbeatService
from services.scheduler.adapters.memory import MemorySchedulerQueue
from services.scheduler.app import create_app as create_health_app
from services.wiring.events import QueueLifecycleSink
from services.wiring.fakes import FakeJobLauncher, FakeMcpProxy, FakeRedis
from services.wiring.mcp_admin import McpAdminService
from tidal.adapters.memory import (
    MemoryAuditRepo,
    MemoryTaskRepo,
    MemoryTenantRepo,
    MemoryUsageRepo,
)

GATEWAY_AUD = "model-gateway"


def build_api_bundle(
    settings: APISettings,
    clock: Any,
    task_repo: MemoryTaskRepo,
    queue: MemorySchedulerQueue,
    tenants: MemoryTenantRepo,
    audit: MemoryAuditRepo,
    usage: MemoryUsageRepo,
    events: QueueLifecycleSink,
    cache: MemoryCache,
    *,
    settlements: SettlementStore | None = None,
    distributions: DistributionStore | None = None,
    notification_prefs: NotificationPreferenceStore | None = None,
    http: httpx.AsyncClient | None = None,
) -> RepoBundle:
    support = _support_repos(task_repo, queue, tenants, audit, usage)
    extras = _api_stores(
        settings,
        clock,
        usage,
        task_repo,
        settlements,
        distributions,
        notification_prefs,
    )
    return _assemble_bundle(
        clock,
        support,
        extras,
        events=events,
        cache=cache,
        http=http,
    )


@dataclass(frozen=True)
class _SupportRepos:
    tasks: MemoryTaskRepo
    queue: MemorySchedulerQueue
    tenants: MemoryTenantRepo
    audits: MemoryAuditRepo
    usage: MemoryUsageRepo
    templates: MemoryTemplateRepo
    outbox: MemoryOutboxRepo
    idempotency: MemoryIdempotencyRepo
    tenant_meta: MemoryTenantMetaRepo

    @property
    def data(self) -> tuple[Any, ...]:
        return (
            self.tasks,
            self.queue,
            self.tenants,
            self.audits,
            self.usage,
            self.templates,
            self.outbox,
            self.idempotency,
            self.tenant_meta,
        )


def _support_repos(
    task_repo: MemoryTaskRepo,
    queue: MemorySchedulerQueue,
    tenants: MemoryTenantRepo,
    audit: MemoryAuditRepo,
    usage: MemoryUsageRepo,
) -> _SupportRepos:
    return _SupportRepos(
        tasks=task_repo,
        queue=queue,
        tenants=tenants,
        audits=audit,
        usage=usage,
        templates=MemoryTemplateRepo(),
        outbox=MemoryOutboxRepo(),
        idempotency=MemoryIdempotencyRepo(),
        tenant_meta=MemoryTenantMetaRepo(),
    )


def _assemble_bundle(
    clock: Any,
    support: _SupportRepos,
    extras: tuple[Any, Any, Any],
    *,
    events: QueueLifecycleSink,
    cache: MemoryCache,
    http: httpx.AsyncClient | None,
) -> RepoBundle:
    settlement_store, distribution_store, preference_store = extras
    return RepoBundle(
        tasks=support.tasks,
        queue=support.queue,
        tenants=support.tenants,
        audits=support.audits,
        usage=support.usage,
        templates=support.templates,
        events=events,
        outbox=support.outbox,
        cache=cache,
        idempotency=support.idempotency,
        tenant_meta=support.tenant_meta,
        readiness=MemoryReadiness(),
        transaction=make_transaction(list(support.data)),
        clock=clock.now,
        http=http,
        settlements=settlement_store,
        distributions=distribution_store,
        notification_prefs=preference_store,
    )


def _api_stores(
    settings: APISettings,
    clock: Any,
    usage: MemoryUsageRepo,
    task_repo: MemoryTaskRepo,
    settlements: SettlementStore | None,
    distributions: DistributionStore | None,
    notification_prefs: NotificationPreferenceStore | None,
) -> tuple[SettlementStore, DistributionStore, NotificationPreferenceStore]:
    return (
        settlements
        or MemorySettlementRepo(
            usage,
            task_repo,
            clock=clock.now,
            pricing=pricing_from(settings),
        ),
        distributions or MemoryDistributionRepo(),
        notification_prefs or MemoryNotificationPreferenceRepo(),
    )


def build_runner_app(
    clock: Any,
    task_repo: MemoryTaskRepo,
    meta_repo: Any,
    launcher: FakeJobLauncher,
    tokens: TokenValidator,
) -> Any:
    return create_runner_app(
        RunnerServices(
            heartbeat=HeartbeatService(
                FakeRedis(), meta_repo, clock=clock.now
            ),
            token_validator=tokens,
            drain=DrainController(
                launcher, meta_repo, FakeRedis(), clock=clock.now
            ),
            task_repo=task_repo,
            ready_check=lambda: True,
        )
    )


def build_health_app(service_name: str) -> Any:
    async def ready() -> bool:
        return True

    return create_health_app(service_name, {"ready": ready})


async def _fake_resolver(host: str, port: int) -> list[str]:
    del host, port
    return ["93.184.216.34"]


def build_mcp_apps(
    clock: Any, tools: list[dict[str, Any]] | None
) -> tuple[McpAdminService, Any]:
    servers = MemoryServerRepo()
    grants = MemoryGrantRepo()
    versions = MemoryToolVersionRepo()
    validator = SsrfValidator(
        host_allowlist=(),
        internal_cidrs=(),
        require_allowlist=False,
        allow_http=False,
        allowed_ports=(443, 80),
        resolver=_fake_resolver,
    )
    registry = RegistryService(servers, grants, validator, clock=clock.now)
    pinning = PinningService(servers, versions, clock=clock.now)
    proxy = FakeMcpProxy(tools)
    admin = McpAdminService(
        registry, pinning, versions, list_tools=proxy.list_tools
    )
    app = create_mcp_app(
        McpGatewaySettings(allow_http=False, require_allowlist=False),
        servers=servers,
        grants=grants,
        tool_versions=versions,
        validator=validator,
        clock=clock.now,
    )
    return admin, app


def build_model_gateway_app(
    usage_repo: MemoryUsageRepo, clock: Any, secret: str
) -> tuple[Any, ModelGatewaySettings]:
    settings = ModelGatewaySettings(
        mock=True, dev_auth_secret=secret, jwt_aud=GATEWAY_AUD
    )
    app = create_model_app(settings, usage_repo=usage_repo, clock=clock.now)
    return app, settings


def build_api_app(
    settings: APISettings,
    bundle: RepoBundle,
    admin: Any,
    *,
    vault: Any = None,
    distributor: Any = None,
    notifier: Any = None,
    scheduling_policy_store: Any = None,
    scheduling_live_store: Any = None,
) -> Any:
    return create_api_app(
        settings,
        bundle,
        mcp_admin_service=admin,
        vault=vault,
        distributor=distributor,
        notifier=notifier,
        scheduling_policy_store=scheduling_policy_store,
        scheduling_live_store=scheduling_live_store,
    )