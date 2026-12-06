"""Scheduler process assembly (Spec 01 §3.1/§3.7).

Network clients are created here; every business object receives only
Protocols/fakes so the loop stays unit-testable.
"""

from __future__ import annotations

import asyncio
import logging
import signal
from datetime import UTC, datetime

import redis.asyncio as redis_asyncio
import uvicorn
from sqlalchemy import text

from services.policy.quota_gate import OrgQuotaGate, usage_from_tasks_async
from services.runner.auth import TokenValidator
from services.runner.gateway import KubernetesGateway
from services.scheduler.adapters.memory import RedisGateStateStore
from services.scheduler.adapters.pg import PgSchedulerQueue, PgSchedulerTaskStore
from services.scheduler.adapters.pg_policy import PgLiveStore, PgPolicyStore
from services.scheduler.app import create_app
from services.scheduler.events import EventConsumer, MemoryEventDeduper, RedisStreamClient
from services.scheduler.kueue import (
    CustomObjectsClusterQueueClient,
    KueueReconciler,
    RedisCqLock,
)
from services.scheduler.launcher import RunnerJobLauncher
from services.scheduler.leader import SchedulerLeader
from services.scheduler.loop import SchedulerLoop, next_window_start
from services.scheduler.metrics import SchedulerMetrics
from services.scheduler.ports import (
    SchedulerRepos,
    SystemClock,
)
from services.scheduler.preemption import PreemptionExecutor
from services.scheduler.status import QueueStatusService
from services.scheduler.window_state import (
    CalendarReloader,
    StaticCalendarSource,
)
from services.wiring.capacity import GatewayNodeProbe, SettingsCapacitySource
from tidal.adapters.pg import (
    PgEventSink,
    PgTaskRepo,
    PgTenantRepo,
    create_engine,
    create_session_factory,
)
from tidal.adapters.pg_org import PgOrgDirectory
from tidal.calendar import (
    CHINA_2026_HOLIDAYS,
    CHINA_2026_MAKEUP_WORKDAYS,
    Override,
    TidalCalendar,
)
from tidal.config import TidalSettings

logger = logging.getLogger(__name__)

SERVICE_PORT = 8001
RUNNER_URL = "http://tidal-runner:8002"
SERVICE_TENANT = "platform"
SERVICE_ROLE = "service"


def build_service_token_provider(
    settings: TidalSettings,
) -> object | None:  # pragma: no cover - wiring
    """Issue short-lived platform service tokens for scheduler -> runner RPCs."""

    if not settings.dev_auth_secret:
        return None
    validator = TokenValidator(settings.dev_auth_secret)

    def _issue() -> str:
        return validator.issue(
            "service:scheduler",
            SERVICE_TENANT,
            role=SERVICE_ROLE,
            ttl_s=3600,
        )

    return _issue


def _build_repos(  # pragma: no cover - wiring
    settings: TidalSettings, session_factory: object
) -> tuple[SchedulerRepos, PgSchedulerQueue]:
    task_repo = PgTaskRepo(session_factory)  # type: ignore[arg-type]
    queue = PgSchedulerQueue(session_factory, settings.claim_lease_s)
    repos = SchedulerRepos(
        tasks=PgSchedulerTaskStore(task_repo, session_factory),
        queue=queue,
        tenants=PgTenantRepo(session_factory),  # type: ignore[arg-type]
        event_sink=PgEventSink(session_factory),  # type: ignore[arg-type]
    )
    return repos, queue


async def _build_runtime(  # pragma: no cover - wiring
    settings: TidalSettings,
    redis: object,
    repos: SchedulerRepos,
    queue: PgSchedulerQueue,
    launcher: object,
    reloader: CalendarReloader,
    metrics: SchedulerMetrics,
    gate_store: RedisGateStateStore,
):
    leader = SchedulerLeader(
        redis, key=settings.leader_key, ttl_s=settings.leader_ttl_s
    )
    kueue = (
        KueueReconciler(
            CustomObjectsClusterQueueClient(),
            settings,
            lock=RedisCqLock(redis),
            metrics=metrics,
        )
        if settings.kueue_enabled
        else None
    )
    status = QueueStatusService(
        queue, _redis_snapshot_store(redis), gate_store=gate_store, settings=settings
    )
    stream = RedisStreamClient(redis)  # type: ignore[arg-type]
    await stream.ensure_group()
    preemption = PreemptionExecutor(
        repos.tasks,
        queue,
        launcher,  # type: ignore[arg-type]
        repos.event_sink,
        next_window_start=lambda now: next_window_start(reloader.calendar, now),
        max_batch=settings.preempt_batch_max,
        metrics=metrics,
    )
    consumer = EventConsumer(
        repos.tasks,
        queue,
        repos.event_sink,
        max_attempts=settings.max_attempts,
        next_window_start=lambda now: next_window_start(reloader.calendar, now),
        preemption=preemption,
        deduper=MemoryEventDeduper(),
        metrics=metrics,
    )
    return leader, kueue, status, stream, preemption, consumer


def _capacity_source(settings: TidalSettings) -> SettingsCapacitySource:
    if settings.capacity_source != "kubernetes":
        return SettingsCapacitySource(settings)
    return SettingsCapacitySource(
        settings, probe=GatewayNodeProbe(KubernetesGateway(in_cluster=True))
    )


async def build_loop(  # pragma: no cover - wiring
    settings: TidalSettings,
    redis: object,
    session_factory: object,
    metrics: SchedulerMetrics,
    launcher: object,
) -> tuple[SchedulerLoop, RedisGateStateStore]:
    repos, queue = _build_repos(settings, session_factory)
    calendar = TidalCalendar(
        tz=settings.tz,
        weekday_windows=settings.parse_weekday_window(),
        weekend_all_day=True,
        holidays=CHINA_2026_HOLIDAYS,
        workday_overrides=CHINA_2026_MAKEUP_WORKDAYS,
        override=Override.AUTO,
        drain_lead=settings.drain_lead,
    )
    reloader = CalendarReloader(
        StaticCalendarSource(calendar), initial_calendar=calendar, initial_version=1
    )
    gate_store = RedisGateStateStore(redis)  # type: ignore[arg-type]
    leader, kueue, status, stream, preemption, consumer = await _build_runtime(
        settings, redis, repos, queue, launcher, reloader, metrics, gate_store
    )
    quota_gate = _quota_gate(session_factory, repos)

    async def quota_exclusions(tenants, now):  # noqa: ANN001, ANN202
        return await quota_gate.exclusions(tenants, now=now)

    loop = SchedulerLoop(
        settings,
        reloader,
        repos,
        launcher,  # type: ignore[arg-type]
        kueue,
        gate_store,
        _capacity_source(settings),
        leader,
        SystemClock(),
        metrics,
        status_service=status,
        preemption=preemption,
        event_consumer=consumer,
        stream=stream,
        quota_exclusions=quota_exclusions,
        policy_store=PgPolicyStore(session_factory),
        live_store=PgLiveStore(session_factory),
    )
    return loop, gate_store


def _quota_gate(session_factory: object, repos: SchedulerRepos) -> OrgQuotaGate:
    """Hierarchical quota gate backed by PG org units and live task usage.

    P1-7: usage is a single grouped SQL aggregate per cycle (cached for the
    cycle's ``now``), not a 100k-row page scan repeated per ancestor unit.
    """

    cache: dict[str, object] = {"now": None, "rows": {}}

    async def _snapshot(now: datetime) -> dict[str, object] | None:
        loader = getattr(repos.tasks, "usage_by_org_unit", None)
        if loader is None:
            return None
        if cache["now"] != now:
            cache["rows"] = await loader(now)
            cache["now"] = now
        return cache["rows"]  # type: ignore[return-value]

    async def usage_provider(unit_ids, now):  # noqa: ANN001, ANN202
        from tidal.quota_tree import Usage

        rows = await _snapshot(now)
        if rows is None:
            # Memory / duck-typed stores keep the compatibility path.
            return await usage_from_tasks_async(repos.tasks, unit_ids, now)
        selected = [rows[unit] for unit in unit_ids if unit in rows]
        return Usage(
            concurrent=sum(row.concurrent for row in selected),
            cpu_hours=sum(row.cpu_hours for row in selected),
            tokens=sum(row.tokens for row in selected),
        )

    return OrgQuotaGate(PgOrgDirectory(session_factory), usage_provider)


def _redis_snapshot_store(redis: object):  # pragma: no cover - wiring
    from services.scheduler.adapters.memory import RedisSnapshotStore

    return RedisSnapshotStore(redis)  # type: ignore[arg-type]


def build_checks(  # pragma: no cover - wiring
    session_factory: object,
    redis: object,
    gate_store: RedisGateStateStore,
    settings: TidalSettings,
):
    async def pg_ok() -> bool:
        async with session_factory() as session:  # type: ignore[operator]
            await session.execute(text("SELECT 1"))
        return True

    async def redis_ok() -> bool:
        return bool(await redis.ping())  # type: ignore[attr-defined]

    async def gate_ok() -> bool:
        gate = await gate_store.read()
        if gate is None:
            return False
        age = (datetime.now(UTC) - gate.snapshot.ts).total_seconds()
        return age <= settings.stale_after_s

    return {"pg": pg_ok, "redis": redis_ok, "gate_state": gate_ok}


async def main() -> None:  # pragma: no cover - process entrypoint
    logging.basicConfig(level=logging.INFO)
    settings = TidalSettings()
    metrics = SchedulerMetrics()
    redis = redis_asyncio.from_url(settings.redis_url, decode_responses=True)
    engine = create_engine(settings.pg_dsn)
    sessions = create_session_factory(engine)
    launcher = RunnerJobLauncher(
        RUNNER_URL, token_provider=build_service_token_provider(settings)  # type: ignore[arg-type]
    )
    loop, gate_store = await build_loop(settings, redis, sessions, metrics, launcher)
    app = create_app(
        "scheduler", build_checks(sessions, redis, gate_store, settings), metrics=metrics
    )
    stop = asyncio.Event()

    def _request_stop(*_: object) -> None:
        stop.set()

    signal.signal(signal.SIGTERM, _request_stop)
    signal.signal(signal.SIGINT, _request_stop)
    server = uvicorn.Server(
        uvicorn.Config(app, host="0.0.0.0", port=SERVICE_PORT, log_level="info")
    )
    try:
        await asyncio.gather(loop.run_forever(stop), server.serve())
    finally:
        stop.set()
        await launcher.aclose()
        await redis.aclose()
        await engine.dispose()


if __name__ == "__main__":  # pragma: no cover
    asyncio.run(main())