"""Application factory: wiring, middleware, routers and services."""

from __future__ import annotations

import os
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from services.apiserver.auth.pat import PatService
from services.apiserver.authz_dep import SubmissionPolicyGuard
from services.apiserver.data_read_gateway import DataReadGateway, DataReadPolicy
from services.apiserver.error_mapping import install_exception_handlers
from services.apiserver.metrics import ApiMetrics
from services.apiserver.middleware import install_middleware
from services.apiserver.repository.distributions import MemoryDistributionRepo
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.repository.notifications import MemoryNotificationPreferenceRepo
from services.apiserver.repository.pg_selfservice import (
    PgMcpConfigStore,
    PgPatStore,
)
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.repository.review import (
    MemoryFeedbackStore,
    MemoryReviewActionStore,
    MemoryReviewItemStore,
)
from services.apiserver.repository.selfservice import (
    MemoryMcpConfigStore,
    MemoryPatStore,
)
from services.apiserver.repository.settlements import MemorySettlementRepo
from services.apiserver.routers import (
    approvals,
    audit,
    audit_proof,
    credentials,
    distributions,
    feedback,
    health,
    mcp,
    mcp_admin,
    mcp_config,
    metrics,
    model_keys,
    notifications,
    org,
    pats,
    policy,
    review,
    scheduling_admin,
    scheduling_live,
    scim,
    settlements,
    subscription,
    tasks,
    templates,
    tenants,
    tidal_status,
    uploads,
    usage,
    workflows,
)
from services.apiserver.routers.auth import build_auth_router
from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.credential_service import CredentialService
from services.apiserver.services.distribution_service import (
    DistributionGuard,
    DistributionService,
)
from services.apiserver.services.feedback_service import FeedbackService
from services.apiserver.services.lifecycle_pat import PatAwareLifecycleSaga
from services.apiserver.services.mcp_config_service import (
    McpConfigService,
    McpToolGuard,
    ToolDiscovery,
)
from services.apiserver.services.metrics_service import MetricsService
from services.apiserver.services.notification_service import NotificationService
from services.apiserver.services.quota_service import QuotaService
from services.apiserver.services.review_service import ReviewService
from services.apiserver.services.settlement_service import (
    SettlementService,
    pricing_from,
)
from services.apiserver.services.status_service import StatusService
from services.apiserver.services.subscription_service import (
    SubscriptionScheduler,
    SubscriptionService,
)
from services.apiserver.services.task_approval_service import TaskApprovalService
from services.apiserver.services.task_inspection import TaskInspectionService
from services.apiserver.services.task_service import TaskService
from services.apiserver.services.template_service import TemplateService
from services.apiserver.services.tenant_service import TenantService
from services.apiserver.services.uploads import UploadService
from services.apiserver.services.uploads import build_store as build_upload_store
from services.apiserver.services.usage_service import UsageService
from services.apiserver.settings import APISettings
from services.apiserver.template_support import (
    configure_workflow_catalog,
    get_workflow_catalog,
)
from services.identity_sync import routes as identity_routes
from services.policy.client import PolicyClient
from services.policy.quota_gate import OrgQuotaGate, usage_from_tasks_async
from services.scheduler.adapters.pg_policy import PgLiveStore, PgPolicyStore
from services.scheduler.policy_store import MemoryLiveStore, MemoryPolicyStore
from services.wiring.audit_path import (
    AnchoringAuditRepo,
    AuditAnchorCoordinator,
    RepoAuditEntryReader,
)
from services.wiring.enterprise import (
    EnterpriseServices,
    build_enterprise_services,
)
from tidal.adapters.pg import (
    PgFeedbackStore,
    PgReviewActionStore,
    PgReviewItemStore,
    PgScimGroupStore,
)
from tidal.adapters.pg_task_approval import PgTaskApprovalStore
from tidal.adapters.subscription import (
    MemorySubscriptionStore,
    PgSubscriptionStore,
)
from tidal.adapters.vault import HostPolicy, LocalKMS, Vault, window_from_task
from tidal.ports import CredentialVault, Distributor, Notifier
from tidal.task_approval import MemoryTaskApprovalStore

# Registry server_name ``tidal`` maps to the gateway proxy path /mcp/{server_name}.
MCP_PREFIX = "/mcp/tidal"


@dataclass(frozen=True)
class _Components:
    audit: AuditService
    tenant: TenantService
    template: TemplateService
    quota: QuotaService
    task: TaskService
    task_inspection: TaskInspectionService
    upload: UploadService
    usage: UsageService
    status: StatusService
    settlement: SettlementService
    credential: CredentialService
    distribution: DistributionService
    notification: NotificationService
    pat: PatService
    mcp_config: McpConfigService
    data_read_gateway: DataReadGateway
    review: ReviewService
    feedback: FeedbackService
    metrics: MetricsService


def _build_components(
    bundle: RepoBundle,
    settings: APISettings,
    metrics: ApiMetrics,
    vault: CredentialVault | None,
    distributor: Distributor | None,
    notifier: Notifier | None,
    *,
    policy_client: PolicyClient | None = None,
    mcp_admin: object | None = None,
    mcp_tool_discovery: ToolDiscovery | None = None,
    org_directory: object | None = None,
) -> _Components:
    audit = AuditService(bundle)
    template = TemplateService(bundle, audit)
    quota = QuotaService(bundle, settings, audit, metrics)
    org_quota = _org_quota_gate(org_directory, bundle, audit)
    settlement = SettlementService(
        bundle.settlements,  # type: ignore[arg-type]
        audit,
        settings,
        bundle.tenants,
    )
    notification = NotificationService(
        bundle.notification_prefs, notifier, audit, settings, bundle.clock
    )
    credential_service = CredentialService(vault, settings)
    mcp_config_service = McpConfigService(
        bundle.mcp_configs,
        settings,
        credentials=credential_service,
        policy_client=policy_client,
        audit=audit,
        discovery=mcp_tool_discovery,
        admin=mcp_admin,
        clock=bundle.clock,
    )
    task_service = TaskService(
        bundle,
        settings,
        audit,
        quota,
        template,
        metrics,
        DistributionGuard(vault, settings),
        notification,
        McpToolGuard(
            bundle.mcp_configs, policy_client=policy_client, audit=audit
        ),
        org_quota=org_quota,
        policy_data=getattr(policy_client, "data", None),
        org_directory=org_directory,
    )
    task_inspection = TaskInspectionService(bundle, settings, task_service)
    return _Components(
        audit=audit,
        tenant=TenantService(bundle, audit),
        template=template,
        quota=quota,
        task=task_service,
        task_inspection=task_inspection,
        upload=UploadService(
            settings,
            bundle.cache,
            bundle.clock,
            store=build_upload_store(settings),
        ),
        usage=UsageService(bundle, settings),
        status=StatusService(bundle, settings),
        settlement=settlement,
        credential=credential_service,
        distribution=DistributionService(
            bundle.distributions, distributor, audit, bundle.clock
        ),
        notification=notification,
        pat=PatService(
            bundle.pats, settings, audit=audit, clock=bundle.clock
        ),
        mcp_config=mcp_config_service,
        data_read_gateway=DataReadGateway(
            DataReadPolicy(), audit_sink=_AuditReadSink(audit)
        ),
        review=ReviewService(
            bundle,
            settings,
            audit,
            inspection=task_inspection,
            notification=notification,
            distributor=distributor,
        ),
        feedback=FeedbackService(bundle, settings, audit),
        metrics=MetricsService(bundle, settings),
    )


def _build_subscription_service(
    bundle: RepoBundle,
    components: _Components,
    session_factory: object | None,
) -> SubscriptionService:
    store = (
        PgSubscriptionStore(session_factory)
        if session_factory is not None
        else MemorySubscriptionStore()
    )
    catalog = get_workflow_catalog()

    def _workflow_task_type(workflow_id: str) -> str | None:
        if not catalog.has(workflow_id):
            return None
        return catalog.get(workflow_id).task_type.value

    return SubscriptionService(
        store,
        submit=components.task.submit,
        clock=bundle.clock,
        tenant_lookup=bundle.tenants.get,
        audit=components.audit,
        workflow_exists=catalog.has,
        workflow_task_type=_workflow_task_type,
    )


def _subscription_tick_seconds() -> float:
    """In-process cron ticker interval (0 disables it; CronJob may call HTTP)."""

    raw = os.environ.get("TIDAL_SUBSCRIPTION_TICK_S", "").strip()
    if not raw:
        return 0.0
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def _org_quota_gate(
    directory: object | None, bundle: RepoBundle, audit: AuditService
) -> OrgQuotaGate | None:
    """Build the hierarchical quota gate when the directory supports quotas."""

    if directory is None:
        return None
    if not hasattr(directory, "list_units") or not hasattr(directory, "list_quotas"):
        return None

    async def usage_provider(unit_ids: frozenset[str], now):
        return await usage_from_tasks_async(bundle.tasks, unit_ids, now)

    return OrgQuotaGate(directory, usage_provider, audit=audit)


def _install_routes(
    app: FastAPI, settings: APISettings, mcp_admin_service: object | None = None
) -> None:
    prefix = settings.api_prefix
    app.include_router(health.router)
    app.include_router(build_auth_router(settings), prefix=prefix)
    app.include_router(tasks.router, prefix=prefix)
    app.include_router(workflows.router, prefix=prefix)
    app.include_router(subscription.router, prefix=prefix)
    app.include_router(subscription.internal_router)
    app.include_router(review.router, prefix=prefix)
    app.include_router(approvals.router, prefix=prefix)
    app.include_router(feedback.router, prefix=prefix)
    app.include_router(metrics.router, prefix=prefix)
    app.include_router(uploads.router, prefix=prefix)
    app.include_router(tenants.router, prefix=prefix)
    app.include_router(templates.router, prefix=prefix)
    app.include_router(audit.router, prefix=prefix)
    app.include_router(usage.router, prefix=prefix)
    app.include_router(settlements.router, prefix=prefix)
    app.include_router(credentials.router, prefix=prefix)
    app.include_router(distributions.router, prefix=prefix)
    app.include_router(notifications.router, prefix=prefix)
    app.include_router(notifications.internal_router)
    app.include_router(tidal_status.router, prefix=prefix)
    app.include_router(org.router, prefix=prefix)
    app.include_router(policy.router)
    app.include_router(audit_proof.router, prefix=prefix)
    app.include_router(audit_proof.internal_router)
    app.include_router(model_keys.router)
    app.include_router(identity_routes.router)
    app.include_router(scim.router)
    app.include_router(pats.router, prefix=prefix)
    app.include_router(mcp_config.router, prefix=prefix)
    app.include_router(scheduling_admin.router, prefix=prefix)
    app.include_router(scheduling_live.router, prefix=prefix)
    app.include_router(mcp.router, prefix=MCP_PREFIX)
    if mcp_admin_service is not None:
        app.include_router(mcp_admin.router, prefix=prefix)


def _with_api_stores(
    bundle: RepoBundle,
    settings: APISettings,
    session_factory: object | None = None,
) -> RepoBundle:
    """Fill additive API stores in bundles built by other composition roots."""

    updates = {}
    if bundle.settlements is None:
        updates["settlements"] = MemorySettlementRepo(
            bundle.usage,
            bundle.tasks,
            clock=bundle.clock,
            pricing=pricing_from(settings),
        )
    if bundle.distributions is None:
        updates["distributions"] = MemoryDistributionRepo()
    if bundle.notification_prefs is None:
        updates["notification_prefs"] = MemoryNotificationPreferenceRepo()
    if bundle.pats is None:
        updates["pats"] = (
            PgPatStore(session_factory)
            if session_factory is not None
            else MemoryPatStore()
        )
    if bundle.mcp_configs is None:
        updates["mcp_configs"] = (
            PgMcpConfigStore(session_factory)
            if session_factory is not None
            else MemoryMcpConfigStore()
        )
    if bundle.review_items is None:
        updates["review_items"] = (
            PgReviewItemStore(session_factory)
            if session_factory is not None
            else MemoryReviewItemStore()
        )
    if bundle.review_actions is None:
        updates["review_actions"] = (
            PgReviewActionStore(session_factory)
            if session_factory is not None
            else MemoryReviewActionStore()
        )
    if bundle.feedback is None:
        updates["feedback"] = (
            PgFeedbackStore(session_factory)
            if session_factory is not None
            else MemoryFeedbackStore()
        )
    if bundle.scim_groups is None and session_factory is not None:
        updates["scim_groups"] = PgScimGroupStore(session_factory)
    return replace(bundle, **updates) if updates else bundle


def _resolve_bundle(
    repos: RepoBundle | None, repo_overrides: RepoBundle | Mapping | None
) -> RepoBundle:
    if repos is not None:
        return repos
    if repo_overrides is None:
        return memory_bundle()
    if isinstance(repo_overrides, RepoBundle):
        return repo_overrides
    return replace(memory_bundle(), **dict(repo_overrides))


async def credential_by_id(vault: CredentialVault | None, cred_id: str):
    """Resolve one credential for lease binding checks (never exposes secrets).

    ``CredentialVault`` only guarantees owner-scoped listing; the concrete
    :class:`Vault` exposes its store internally.  Assemblies that cannot look a
    credential up by id therefore never get a lookup callable, so the lease
    service keeps its previous behaviour instead of silently accepting any id.
    """

    if vault is None:
        return None
    getter = getattr(vault, "get_credential", None)
    if callable(getter):
        return await getter(cred_id)
    store = getattr(vault, "_store", None)
    store_getter = getattr(store, "get", None)
    if callable(store_getter):
        return await store_getter(cred_id)
    return None


def _build_default_vault(
    bundle: RepoBundle,
    settings: APISettings,
    *,
    policy_client: PolicyClient | None = None,
    lease_service: object | None = None,
    subject_resolver=None,
    token_registry: object | None = None,
) -> CredentialVault | None:
    reference = settings.vault_master_key_ref.strip()
    if not reference:
        return None
    policy = HostPolicy(
        entries=tuple(settings.credential_allowed_hosts),
        per_owner={
            owner: tuple(hosts)
            for owner, hosts in settings.credential_owner_hosts.items()
        },
        require=settings.credential_require_allowlist,
    )

    async def lookup(task_id: str):
        task = await bundle.tasks.get(task_id)
        if task is None:
            return None
        return window_from_task(task, grace_s=settings.distribution_grace_s)

    return Vault(
        LocalKMS.from_ref(reference),
        audit=bundle.audits,
        clock=bundle.clock,
        host_policy=policy,
        platform_admins=frozenset(settings.vault_platform_admins),
        task_window_lookup=lookup,
        max_ttl_s=settings.credential_max_ttl_s,
        max_secret_bytes=settings.credential_max_secret_bytes,
        policy_client=policy_client,
        leases=lease_service,
        subject_resolver=subject_resolver,
        token_registry=token_registry,
    )


class _AuditReadSink:
    """Adapt :class:`DataReadGateway` events onto the hash-chained audit log."""

    def __init__(self, audit: AuditService) -> None:
        self._audit = audit

    async def append(self, event: dict) -> None:
        payload = {
            key: value
            for key, value in event.items()
            if key not in {"action", "actor", "tenant_id"}
        }
        await self._audit.append(
            tenant_id=event.get("tenant_id"),
            actor=str(event.get("actor") or "system"),
            action=str(event.get("action") or "data.read"),
            resource_type="data",
            resource_id=str(event.get("prefix") or ""),
            payload=payload,
        )


_STATE_SERVICES = {
    "audit_service": "audit",
    "tenant_service": "tenant",
    "template_service": "template",
    "quota_service": "quota",
    "task_service": "task",
    "task_inspection_service": "task_inspection",
    "upload_service": "upload",
    "usage_service": "usage",
    "status_service": "status",
    "settlement_service": "settlement",
    "credential_service": "credential",
    "distribution_service": "distribution",
    "notification_service": "notification",
    "pat_service": "pat",
    "mcp_config_service": "mcp_config",
    "data_read_gateway": "data_read_gateway",
    "review_service": "review",
    "feedback_service": "feedback",
    "metrics_service": "metrics",
}


def _install_state(
    app: FastAPI,
    settings: APISettings,
    bundle: RepoBundle,
    metrics: ApiMetrics,
    components: _Components,
    vault: CredentialVault | None,
    distributor: Distributor | None,
    notifier: Notifier | None,
    mcp_admin_service: object | None,
    enterprise: EnterpriseServices,
) -> None:
    app.state.settings = settings
    app.state.repos = bundle
    app.state.metrics = metrics
    for attribute, field in _STATE_SERVICES.items():
        setattr(app.state, attribute, getattr(components, field))
    app.state.vault = vault
    app.state.distributor = distributor
    app.state.notifier = notifier
    app.state.mcp_admin = mcp_admin_service
    app.state.pat_store = bundle.pats
    app.state.mcp_config_store = bundle.mcp_configs
    app.state.policy_client = enterprise.policy_client
    app.state.org_directory = enterprise.org_directory
    app.state.lease_service = enterprise.lease_service
    app.state.approval_service = enterprise.approval_service
    app.state.virtual_key_registry = enterprise.virtual_key_registry
    app.state.audit_anchor_service = enterprise.audit_anchor_service
    app.state.audit_entry_reader = enterprise.audit_entry_reader
    app.state.lifecycle_saga = PatAwareLifecycleSaga(
        enterprise.lifecycle_saga,
        bundle.pats,
        audit=components.audit,
    )
    app.state.sovereignty_status = enterprise.sovereignty_status


def _install_cors(app: FastAPI, settings: APISettings) -> None:
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["*"],
            allow_headers=["*"],
        )


def _install_openapi(app: FastAPI) -> None:
    """Publish the bearer scheme the gateway actually enforces.

    FastAPI only auto-documents ``Security(...)`` dependencies; this app
    authenticates through a request dependency instead, so the scheme and
    per-operation security requirements are injected explicitly.
    """

    base_openapi = app.openapi

    def custom_openapi() -> dict:
        if app.openapi_schema:
            return app.openapi_schema
        schema = base_openapi()
        components = schema.setdefault("components", {})
        schemes = components.setdefault("securitySchemes", {})
        schemes["bearerAuth"] = {
            "type": "http",
            "scheme": "bearer",
            "bearerFormat": "JWT 或 pat_<uid>_<random>",
            "description": "Platform JWT or PAT; PATs need the matching scope.",
        }
        for path, operations in schema.get("paths", {}).items():
            if not path.startswith("/api/v1/"):
                continue
            for operation in operations.values():
                if isinstance(operation, dict) and "security" not in operation:
                    operation["security"] = [{"bearerAuth": []}]
        app.openapi_schema = schema
        return schema

    app.openapi = custom_openapi  # type: ignore[method-assign]


def create_app(
    settings: APISettings,
    repos: RepoBundle | None = None,
    *,
    repo_overrides: RepoBundle | Mapping | None = None,
    mcp_admin_service: object | None = None,
    vault: CredentialVault | None = None,
    distributor: Distributor | None = None,
    notifier: Notifier | None = None,
    policy_client: PolicyClient | None = None,
    org_directory: object | None = None,
    session_factory: object | None = None,
    anchor_audit_writes: bool = False,
    lease_service: object | None = None,
    approval_service: object | None = None,
    virtual_key_registry: object | None = None,
    audit_anchor_service: object | None = None,
    audit_entry_reader: object | None = None,
    sovereignty_status: dict | None = None,
    lifecycle_saga: object | None = None,
    mcp_tool_discovery: ToolDiscovery | None = None,
    scheduling_policy_store: object | None = None,
    scheduling_live_store: object | None = None,
    jit_token_registry: object | None = None,
    redis: object | None = None,
    subscription_service: SubscriptionService | None = None,
    task_approval_store: object | None = None,
) -> FastAPI:
    """Build an isolated application instance (no env reads, no uvicorn)."""

    # Spec 13 §7 production assembly: bind the catalogue to the configured
    # workflow directory before any request can reach GET /workflows or a
    # workflow submission.  An empty setting keeps the repository/mount
    # resolution order in ``default_workflow_root``.
    configure_workflow_catalog(settings.workflow_dir or None)
    bundle = _resolve_bundle(repos, repo_overrides)
    bundle = _with_api_stores(bundle, settings, session_factory)
    metrics = ApiMetrics()
    policy_store = scheduling_policy_store or (
        PgPolicyStore(session_factory)
        if session_factory is not None
        else MemoryPolicyStore()
    )
    live_store = scheduling_live_store or (
        PgLiveStore(session_factory)
        if session_factory is not None
        else MemoryLiveStore()
    )

    async def task_window_lookup(task_id: str):
        task = await bundle.tasks.get(task_id)
        if task is None:
            return None
        return window_from_task(task, grace_s=settings.distribution_grace_s)

    # The vault is created after enterprise services (it needs the lease
    # service); the holder lets the lease service resolve credential ids while
    # keeping the dependency acyclic.
    vault_holder: dict[str, CredentialVault | None] = {"vault": vault}
    will_have_vault = vault is not None or bool(
        settings.vault_master_key_ref.strip()
    )

    async def credential_lookup(cred_id: str):
        current = vault_holder["vault"]
        if current is None:
            return None
        return await credential_by_id(current, cred_id)

    enterprise = build_enterprise_services(
        settings,
        audit_repo=bundle.audits,
        clock=bundle.clock,
        session_factory=session_factory,
        org_directory=org_directory,
        policy_client=policy_client,
        task_window_lookup=task_window_lookup,
        credential_lookup=credential_lookup if will_have_vault else None,
        redis=redis,
    )
    overrides = {
        name: value
        for name, value in {
            "lease_service": lease_service,
            "approval_service": approval_service,
            "virtual_key_registry": virtual_key_registry,
            "audit_anchor_service": audit_anchor_service,
            "audit_entry_reader": audit_entry_reader,
            "sovereignty_status": sovereignty_status,
            "lifecycle_saga": lifecycle_saga,
        }.items()
        if value is not None
    }
    if overrides:
        enterprise = replace(enterprise, **overrides)
    if anchor_audit_writes:
        coordinator = AuditAnchorCoordinator(
            enterprise.audit_anchor_service, enterprise.audit_entry_reader
        )
        bundle = replace(
            bundle,
            audits=AnchoringAuditRepo(
                bundle.audits, coordinator, clock=bundle.clock
            ),
        )
        enterprise = replace(
            enterprise, audit_entry_reader=RepoAuditEntryReader(bundle.audits)
        )
    async def _vault_subject_resolver(uid: str, now):  # noqa: ANN202
        from services.policy.subjects import resolve_subject

        return await resolve_subject(
            uid, directory=enterprise.org_directory, now=now
        )

    resolved_vault = vault if vault is not None else _build_default_vault(
        bundle,
        settings,
        policy_client=enterprise.policy_client,
        lease_service=enterprise.lease_service,
        subject_resolver=_vault_subject_resolver,
        token_registry=jit_token_registry,
    )
    vault_holder["vault"] = resolved_vault
    components = _build_components(
        bundle,
        settings,
        metrics,
        resolved_vault,
        distributor,
        notifier,
        policy_client=enterprise.policy_client,
        mcp_admin=mcp_admin_service,
        mcp_tool_discovery=mcp_tool_discovery,
        org_directory=enterprise.org_directory,
    )

    approval_store = task_approval_store or (
        PgTaskApprovalStore(session_factory)
        if session_factory is not None
        else MemoryTaskApprovalStore()
    )
    task_approvals = TaskApprovalService(
        approval_store, bundle, components.audit, clock=bundle.clock
    )
    subscriptions = subscription_service or _build_subscription_service(
        bundle, components, session_factory
    )
    tick_s = _subscription_tick_seconds()
    scheduler = (
        SubscriptionScheduler(subscriptions, interval_s=tick_s) if tick_s > 0 else None
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Load the 135-definition bundle during startup so a production
        # deployment proves the mounted directory is usable before serving
        # traffic (the catalogue is otherwise lazy and a mis-mount would show
        # up as empty business metadata).
        catalog = get_workflow_catalog()
        if settings.workflow_dir and len(catalog) == 0:
            # A deployment that explicitly points at a bundle but finds nothing
            # must not serve traffic: every workflow submission would 404.
            raise RuntimeError(
                "workflow bundle is empty or unreadable: "
                f"{settings.workflow_dir!r}"
            )
        _app.state.workflow_catalog = catalog
        if settings.seed_templates:
            await components.template.ensure_seeded()
        if scheduler is not None:
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                await scheduler.stop()

    app = FastAPI(
        title="TidalAgent Platform API",
        version="0.1.0",
        description=(
            "Control-plane API for task submission, scheduling, credentials, "
            "distribution, policy and user self-service MCP/PAT configuration. "
            "Every response uses the `{success,data,error,meta}` envelope. "
            "Authenticate with a platform JWT or `Authorization: Bearer pat_...`."
        ),
        lifespan=lifespan,
        openapi_url=f"{settings.api_prefix}/openapi.json",
        docs_url=f"{settings.api_prefix}/docs",
        redoc_url=f"{settings.api_prefix}/redoc",
        openapi_tags=[
            {"name": "tasks", "description": "Submit, inspect and cancel tasks."},
            {"name": "mcp", "description": "Platform MCP server (JSON-RPC 2.0)."},
            {
                "name": "mcp-selfservice",
                "description": "Consumer MCP catalog and per-user connector bindings.",
            },
            {
                "name": "pats",
                "description": "Personal access tokens for REST and MCP clients.",
            },
            {"name": "credentials", "description": "Vault-managed credentials."},
            {"name": "audit", "description": "Hash-chained audit queries."},
        ],
    )
    _install_state(
        app,
        settings,
        bundle,
        metrics,
        components,
        resolved_vault,
        distributor,
        notifier,
        mcp_admin_service,
        enterprise,
    )
    app.state.subscription_service = subscriptions
    app.state.task_approval_service = task_approvals
    if redis is not None:
        app.state.redis = redis
    app.state.submission_guard = SubmissionPolicyGuard(
        enterprise.policy_client,
        directory=enterprise.org_directory,
        audit=components.audit,
    )
    app.state.scheduling_policy_store = policy_store
    app.state.scheduling_live_store = live_store
    install_middleware(app)
    install_exception_handlers(app)
    _install_cors(app, settings)
    _install_routes(app, settings, mcp_admin_service)
    _install_openapi(app)
    return app