"""In-process assembly of all six services with memory adapters.

This is the composition root used by the end-to-end tests and by
``scripts/run_dev.sh`` memory mode.  Every business component (apiserver,
scheduler loop, watchdog loop, runner reconciler/app, model gateway, MCP
gateway) is the real service implementation; only the infrastructure adapters
are swapped for deterministic fakes.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from services.apiserver.repository.memory import MemoryCache
from services.apiserver.settings import APISettings
from services.modelgateway.config import ModelGatewaySettings
from services.runner.auth import TokenValidator
from services.runner.reconciler import ReconcileOutcome, TaskReconciler
from services.runner.repositories import MemoryRunMetadataRepo
from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.events import EventConsumer
from services.scheduler.loop import SchedulerLoop
from services.scheduler.policy_store import MemoryLiveStore, MemoryPolicyStore
from services.scheduler.stream import StreamEvent
from services.watchdog.loop import WatchdogLoop
from services.watchdog.signals import SIGNAL_SPECS
from services.wiring.fakes import FakeJobLauncher, FakeK8s, MemoryArtifactReader
from services.wiring.mcp_admin import McpAdminService
from services.wiring.memory_apps import (
    build_api_app,
    build_health_app,
    build_mcp_apps,
    build_model_gateway_app,
    build_runner_app,
)
from services.wiring.memory_runtime import (
    build_reconciler,
    build_scheduler,
    build_stores,
    build_watchdog,
    healthy_values,
)
from services.wiring.memory_services import build_memory_services
from tidal.adapters.memory import (
    MemoryAuditRepo,
    MemoryEventSink,
    MemoryTaskRepo,
    MemoryTenantRepo,
    MemoryUsageRepo,
)
from tidal.calendar import TidalCalendar
from tidal.models import Task

__all__ = [
    "DEFAULT_SECRET",
    "FIXED_NOW",
    "GATEWAY_AUD",
    "MemoryStack",
    "StackClock",
    "build_memory_stack",
    "fail_closed_values",
    "healthy_values",
    "make_memory_settings",
]

TZ = ZoneInfo("Asia/Shanghai")
FIXED_NOW = datetime(2026, 11, 20, 21, 0, tzinfo=TZ)
DEFAULT_SECRET = "memory-stack-secret-0123456789abcdef"
GATEWAY_AUD = "model-gateway"


def make_memory_settings(**overrides: Any) -> APISettings:
    """Deterministic settings: instant ramp, dev auth, high quotas."""

    values: dict[str, Any] = {
        "dev_auth": True,
        "dev_auth_secret": DEFAULT_SECRET,
        # Memory stack has no org directory; enforce is production-only.
        "policy_mode": "shadow",
        "submit_rate_per_min": 10_000,
        "max_queue_depth_per_tenant": 1_000,
        "ramp_up_s": 0,
        "start_streak": 1,
        "stop_streak": 2,
        "min_state_s": 0,
        "seed_templates": False,
        "mcp_rate_limit_rps": 1_000,
        "mcp_submit_per_min": 1_000,
        "mcp_session_submit_cap": 1_000,
        "credential_allowed_hosts": [
            ".example.com",
            "git.example.com",
            "files.example.com",
            "hooks.example.com",
        ],
        "credential_require_allowlist": True,
        "vault_platform_admins": ["admin"],
        "cost_cpu_hour": 2.0,
        "cost_per_1k_tokens": 0.5,
        "cost_per_1k_completion_tokens": 1.5,
    }
    values.update(overrides)
    return APISettings(**values)


def fail_closed_values() -> dict[str, float]:
    return {spec.name: spec.fail_value for spec in SIGNAL_SPECS}


class StackClock:
    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def advance(self, **kwargs: float) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


@dataclass
class MemoryStack:
    settings: APISettings
    clock: Any
    task_repo: MemoryTaskRepo
    tasks: MemorySchedulerTaskStore
    queue: MemorySchedulerQueue
    tenants: MemoryTenantRepo
    audit: MemoryAuditRepo
    usage: MemoryUsageRepo
    events: MemoryEventSink
    gate_store: MemoryGateStateStore
    meta_repo: MemoryRunMetadataRepo
    cache: MemoryCache
    k8s: FakeK8s
    launcher: FakeJobLauncher
    artifacts: MemoryArtifactReader
    calendar: TidalCalendar
    apiserver: Any
    scheduler_loop: SchedulerLoop
    scheduler_app: Any
    watchdog_loop: WatchdogLoop
    watchdog_app: Any
    runner_app: Any
    modelgateway_app: Any
    mcpgateway_app: Any
    token_validator: TokenValidator
    gateway_settings: ModelGatewaySettings
    event_consumer: EventConsumer
    mcp_admin: McpAdminService
    reconciler: TaskReconciler
    services: Any
    vault: Any
    distributor: Any
    notifier: Any
    inapp_store: Any
    distribution_store: Any
    git_host: Any
    policy_store: MemoryPolicyStore
    live_store: MemoryLiveStore

    # -- cycles -------------------------------------------------------------
    async def run_watchdog(self, now: datetime | None = None):
        return await self.watchdog_loop.run_once(now or self.clock.now())

    async def run_scheduler(self, now: datetime | None = None):
        return await self.scheduler_loop.run_once(now or self.clock.now())

    async def run_cycle(self):
        snapshot = await self.run_watchdog()
        report = await self.run_scheduler()
        return snapshot, report

    # -- runner observations ------------------------------------------------
    async def mark_job_running(self, task_id: str) -> ReconcileOutcome | None:
        job = await self.k8s.set_running(task_id)
        return None if job is None else await self._runner_event(job)

    async def fail_job(
        self, task_id: str, exit_code: int, *, reason: str | None = None
    ) -> ReconcileOutcome | None:
        job = await self.k8s.set_terminal(task_id, exit_code, reason=reason)
        return None if job is None else await self._runner_event(job)

    async def complete_job(
        self, task_id: str, exit_code: int = 0
    ) -> ReconcileOutcome | None:
        return await self.fail_job(task_id, exit_code)

    async def _runner_event(self, job: dict[str, Any]) -> ReconcileOutcome | None:
        return await self.reconciler.on_job_event("MODIFIED", job)

    # -- runner-side state --------------------------------------------------
    async def set_checkpoint(self, task_id: str, *, step: int) -> str:
        task = await self._require_task(task_id)
        uri = (
            f"s3://{self.settings.s3_bucket}/{task.tenant_id}/{task_id}"
            f"/checkpoints/{step}"
        )
        meta = await self.meta_repo.get(task_id)
        if meta is None:
            raise AssertionError("run metadata is missing; was the job launched?")
        await self.meta_repo.save(meta.with_checkpoint(uri, step, self.clock.now()))
        return uri

    async def write_manifest(self, task_id: str) -> str:
        task = await self._require_task(task_id)
        prefix = self.settings.object_store_tenant_prefix.strip("/")
        scoped = f"{prefix}/{task.tenant_id}" if prefix else task.tenant_id
        uri = (
            f"s3://{self.settings.s3_bucket}/{scoped}/{task_id}"
            "/artifacts/manifest.json"
        )
        self.artifacts.put_json(
            uri,
            {
                "task_id": task.id,
                "tenant_id": task.tenant_id,
                "handler": task.task_type.value,
                "files": [],
                "created_at": self.clock.now().isoformat(),
            },
        )
        return uri

    async def apply_usage_event(
        self, task_id: str, *, tokens: int, cpu_seconds: float
    ) -> None:
        event = StreamEvent(
            event_id=f"usage-{task_id}",
            kind="usage",
            payload={
                "task_id": task_id,
                "tokens": tokens,
                "cpu_seconds": cpu_seconds,
            },
        )
        await self.event_consumer.handle(event, self.clock.now())

    async def _require_task(self, task_id: str) -> Task:
        task = await self.task_repo.get(task_id)
        if task is None:
            raise AssertionError(f"unknown task {task_id}")
        return task

    # -- tokens -------------------------------------------------------------
    async def issue_runner_token(self, task_id: str) -> str:
        task = await self._require_task(task_id)
        return self.token_validator.issue(sub=task.id, tenant=task.tenant_id)

    def issue_gateway_token(self, tenant_id: str, task_id: str | None = None) -> str:
        import jwt

        # PyJWT in the gateways verifies exp against wall-clock time.
        now = int(datetime.now(UTC).timestamp())
        claims: dict[str, Any] = {
            "sub": "gateway-user",
            "tidal:tenant": tenant_id,
            "tidal:role": "employee",
            "aud": GATEWAY_AUD,
            "iat": now,
            "exp": now + 3600,
        }
        if task_id is not None:
            claims["tidal:task"] = task_id
        return jwt.encode(claims, DEFAULT_SECRET, algorithm="HS256")


def _build_stack_apps(settings: APISettings, clock: Any, usage: Any, mcp_tools):
    mcp_admin, mcp_app = build_mcp_apps(clock, mcp_tools)
    model_app, gateway_settings = build_model_gateway_app(
        usage, clock, settings.dev_auth_secret
    )
    return mcp_admin, mcp_app, model_app, gateway_settings


def _api_app(
    settings: APISettings,
    bundle: Any,
    services: Any,
    admin: Any,
    *,
    policy_store: Any,
    live_store: Any,
) -> Any:
    return build_api_app(
        settings,
        bundle,
        admin,
        vault=services.vault,
        distributor=services.distributor,
        notifier=services.notifier,
        scheduling_policy_store=policy_store,
        scheduling_live_store=live_store,
    )


def _make_stack(
    *,
    settings: APISettings,
    clock: Any,
    stores: Any,
    bundle: Any,
    services: Any,
    calendar: TidalCalendar,
    scheduler_loop: SchedulerLoop,
    watchdog_loop: WatchdogLoop,
    consumer: EventConsumer,
    reconciler: TaskReconciler,
    apps: tuple[Any, Any, Any, ModelGatewaySettings],
    tokens: TokenValidator,
    policy_store: MemoryPolicyStore,
    live_store: MemoryLiveStore,
) -> MemoryStack:
    mcp_admin, mcp_app, model_app, gateway_settings = apps
    return MemoryStack(
        settings=settings, clock=clock,
        task_repo=stores.task_repo, tasks=stores.tasks, queue=stores.queue,
        tenants=stores.tenants, audit=stores.audit, usage=stores.usage,
        events=stores.events, gate_store=stores.gate_store,
        meta_repo=stores.meta_repo, cache=stores.cache, k8s=stores.k8s,
        launcher=stores.launcher, artifacts=stores.artifacts,
        calendar=calendar,
        apiserver=_api_app(
            settings,
            bundle,
            services,
            mcp_admin,
            policy_store=policy_store,
            live_store=live_store,
        ),
        scheduler_loop=scheduler_loop,
        scheduler_app=build_health_app("scheduler"),
        watchdog_loop=watchdog_loop,
        watchdog_app=build_health_app("watchdog"),
        runner_app=build_runner_app(
            clock, stores.task_repo, stores.meta_repo, stores.launcher, tokens
        ),
        modelgateway_app=model_app, mcpgateway_app=mcp_app,
        token_validator=tokens, gateway_settings=gateway_settings,
        event_consumer=consumer, mcp_admin=mcp_admin, reconciler=reconciler,
        services=services, vault=services.vault,
        distributor=services.distributor, notifier=services.notifier,
        inapp_store=services.inapp,
        distribution_store=services.distribution_store,
        git_host=services.git,
        policy_store=policy_store,
        live_store=live_store,
    )


def build_memory_stack(
    *,
    now: datetime = FIXED_NOW,
    settings: APISettings | None = None,
    watchdog_values: dict[str, float] | None = None,
    prometheus_stale: bool = False,
    mcp_tools: list[dict[str, Any]] | None = None,
    force_open: bool = False,
    clock: Any | None = None,
    http: httpx.AsyncClient | None = None,
    watermark: Any = None,
) -> MemoryStack:
    settings = settings or make_memory_settings()
    clock = clock or StackClock(now)
    stores = build_stores(settings, clock, http=http)
    services = build_memory_services(settings, clock, stores)
    bundle = replace(
        stores.bundle,
        distributions=services.api_distributions,
        notification_prefs=services.notification_prefs,
        http=http,
    )
    reconciler = build_reconciler(
        settings, clock, stores, terminal_hook=services.fanout.handle
    )
    policy_store = MemoryPolicyStore()
    live_store = MemoryLiveStore()
    calendar, scheduler_loop, consumer = build_scheduler(
        settings,
        clock,
        stores,
        force_open,
        watermark=watermark,
        policy_store=policy_store,
        live_store=live_store,
    )
    watchdog_loop = build_watchdog(
        settings, clock, stores, watchdog_values, prometheus_stale
    )
    apps = _build_stack_apps(settings, clock, stores.usage, mcp_tools)
    tokens = TokenValidator(settings.dev_auth_secret, clock=clock.now)
    return _make_stack(
        settings=settings,
        clock=clock,
        stores=stores,
        bundle=bundle,
        services=services,
        calendar=calendar,
        scheduler_loop=scheduler_loop,
        watchdog_loop=watchdog_loop,
        consumer=consumer,
        reconciler=reconciler,
        apps=apps,
        tokens=tokens,
        policy_store=policy_store,
        live_store=live_store,
    )