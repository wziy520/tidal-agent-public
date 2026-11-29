"""Store and loop builders for the in-process memory stack.

Extracted from :mod:`services.wiring.memory_stack` to keep the composition
root focused on the public stack object.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import httpx

from services.apiserver.repository.memory import MemoryCache
from services.apiserver.repository.protocols import RepoBundle
from services.apiserver.settings import APISettings
from services.runner.artifacts import ArtifactCollector
from services.runner.reconciler import TaskReconciler
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.retry import FixedRng, RetryPolicy
from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.events import EventConsumer
from services.scheduler.loop import SchedulerLoop
from services.scheduler.ports import SchedulerRepos
from services.scheduler.window_state import CalendarReloader, StaticCalendarSource
from services.watchdog.emergency import EmergencyDetector
from services.watchdog.gate import GateController
from services.watchdog.loop import WatchdogLoop
from services.watchdog.publish import EmergencyPublisher, MemoryNonceStore
from services.wiring.capacity import SettingsCapacitySource
from services.wiring.events import QueueLifecycleSink
from services.wiring.fakes import (
    FakeJobLauncher,
    FakeJsonSink,
    FakeK8s,
    FakePromClient,
    MemoryArtifactReader,
)
from services.wiring.memory_apps import build_api_bundle
from tidal.adapters.memory import (
    MemoryAuditRepo,
    MemoryEventSink,
    MemoryTaskRepo,
    MemoryTenantRepo,
    MemoryUsageRepo,
)
from tidal.calendar import Override, TidalCalendar

HEALTHY_SIGNALS: dict[str, float] = {
    "ttft_p99_s": 0.3,
    "tpot_p99_s": 0.02,
    "queue_depth": 5.0,
    "kv_free_ratio": 0.8,
    "cpu_free_ratio": 0.8,
    "mem_free_ratio": 0.8,
    "psi_cpu": 0.01,
    "agent_cpu_usage_ratio": 0.5,
    "llm_requests_per_s": 5.0,
}


def healthy_values() -> dict[str, float]:
    return dict(HEALTHY_SIGNALS)


@dataclass(frozen=True)
class MemoryStores:
    task_repo: MemoryTaskRepo
    tasks: MemorySchedulerTaskStore
    queue: MemorySchedulerQueue
    tenants: MemoryTenantRepo
    audit: MemoryAuditRepo
    usage: MemoryUsageRepo
    events: MemoryEventSink
    sink: QueueLifecycleSink
    gate_store: MemoryGateStateStore
    meta_repo: MemoryRunMetadataRepo
    cache: MemoryCache
    k8s: FakeK8s
    launcher: FakeJobLauncher
    artifacts: MemoryArtifactReader
    bundle: RepoBundle


def build_stores(
    settings: APISettings, clock: Any, http: httpx.AsyncClient | None = None
) -> MemoryStores:
    task_repo = MemoryTaskRepo()
    tasks = MemorySchedulerTaskStore(task_repo)
    queue = MemorySchedulerQueue(clock=clock.now)
    tenants = MemoryTenantRepo()
    audit = MemoryAuditRepo()
    usage = MemoryUsageRepo()
    events = MemoryEventSink()
    meta_repo = MemoryRunMetadataRepo()
    cache = MemoryCache()
    sink = QueueLifecycleSink(events, queue, meta_repo)
    k8s = FakeK8s()
    launcher = FakeJobLauncher(k8s, meta_repo, clock.now)
    artifacts = MemoryArtifactReader()
    bundle = build_api_bundle(
        settings, clock, task_repo, queue, tenants, audit, usage, sink, cache, http=http
    )
    return MemoryStores(
        task_repo=task_repo,
        tasks=tasks,
        queue=queue,
        tenants=tenants,
        audit=audit,
        usage=usage,
        events=events,
        sink=sink,
        gate_store=MemoryGateStateStore(),
        meta_repo=meta_repo,
        cache=cache,
        k8s=k8s,
        launcher=launcher,
        artifacts=artifacts,
        bundle=bundle,
    )


def build_reconciler(
    settings: APISettings,
    clock: Any,
    stores: MemoryStores,
    terminal_hook: Any = None,
) -> TaskReconciler:
    return TaskReconciler(
        gateway=stores.k8s,
        task_repo=stores.task_repo,
        event_sink=stores.sink,
        meta_repo=stores.meta_repo,
        launcher=stores.launcher,
        collector=ArtifactCollector(
            stores.artifacts, bucket=settings.s3_bucket, clock=clock.now
        ),
        retry_policy=RetryPolicy(),
        clock=clock.now,
        rng_factory=lambda: FixedRng(0.5),
        terminal_hook=terminal_hook,
    )


def build_scheduler(
    settings: APISettings,
    clock: Any,
    stores: MemoryStores,
    force_open: bool,
    watermark: Any = None,
    *,
    policy_store: Any = None,
    live_store: Any = None,
) -> tuple[TidalCalendar, SchedulerLoop, EventConsumer]:
    calendar = TidalCalendar.default_2026(
        tz=settings.tz,
        override=Override.FORCE_OPEN if force_open else Override.AUTO,
        drain_lead=settings.drain_lead,
    )
    reloader = CalendarReloader(
        StaticCalendarSource(calendar),
        initial_calendar=calendar,
        initial_version=1,
    )
    repos = SchedulerRepos(
        tasks=stores.tasks,
        queue=stores.queue,
        tenants=stores.tenants,
        event_sink=stores.sink,
    )
    consumer = EventConsumer(
        stores.tasks, stores.queue, stores.sink, max_attempts=settings.max_attempts
    )
    loop = SchedulerLoop(
        settings,
        reloader,
        repos,
        stores.launcher,
        None,
        stores.gate_store,
        SettingsCapacitySource(settings),
        None,
        clock,
        None,
        event_consumer=consumer,
        watermark=watermark,
        policy_store=policy_store,
        live_store=live_store,
    )
    return calendar, loop, consumer


def build_watchdog(
    settings: APISettings,
    clock: Any,
    stores: MemoryStores,
    values: dict[str, float] | None,
    stale: bool,
) -> WatchdogLoop:
    return WatchdogLoop(
        settings,
        FakePromClient(values or healthy_values(), stale=stale),
        stores.gate_store,
        GateController(settings, tp8_required=settings.tp8_gate_enabled),
        EmergencyDetector(settings),
        EmergencyPublisher(FakeJsonSink(), MemoryNonceStore()),
        clock=clock,
    )