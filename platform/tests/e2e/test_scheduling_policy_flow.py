"""E7a end-to-end: admin edits policy, scheduler hot-loads, live view reflects it.

The stack is assembled from the real apiserver, the real scheduler loop and
memory infrastructure, so the test exercises the same code path as production
(HTTP -> PG store -> scheduler cycle -> live snapshot).
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.loop import SchedulerLoop
from services.scheduler.policy_store import MemoryLiveStore, MemoryPolicyStore
from services.scheduler.ports import CapacitySnapshot, SchedulerRepos
from services.scheduler.window_state import (
    CalendarReloader,
    StaticCalendarSource,
    WindowController,
    WindowPhase,
)
from tests.conftest import FIXED_NOW
from tests.unit.apiserver.conftest import (
    FixedClock,
    code_dev_payload,
    headers_for,
    make_settings,
    seed_tenant,
)
from tidal.adapters.memory import MemoryEventSink, MemoryTaskRepo
from tidal.calendar import TidalCalendar
from tidal.headroom import Hysteresis
from tidal.models import HeadroomSnapshot
from tidal.scheduling_policy import PriorityBand

SETTINGS = make_settings()


class FakeLauncher:
    def __init__(self) -> None:
        self.launched: list[str] = []
        self.drained: list[str] = []

    async def launch(self, task, tenant) -> str:
        self.launched.append(task.id)
        return f"tidal-{task.id[:8]}"

    async def cancel(self, job_name: str) -> None:
        return None

    async def signal_drain(self, job_name: str) -> None:
        self.drained.append(job_name)


class Capacity:
    async def snapshot(self) -> CapacitySnapshot:
        return CapacitySnapshot(
            node_count=10,
            allocatable_cpu=100.0,
            allocatable_mem_gb=200.0,
            agent_cpu_budget=100.0,
        )


class Leader:
    is_leader = True
    fence = 3

    async def try_acquire(self) -> bool:
        return True

    async def renew(self) -> bool:
        return True

    async def confirm(self) -> bool:
        return True

    async def release(self) -> None:
        return None


def build_stack():
    clock = FixedClock(FIXED_NOW)
    task_repo = MemoryTaskRepo()
    queue = MemorySchedulerQueue(clock=clock.now)
    bundle = replace(memory_bundle(clock=clock.now), tasks=task_repo, queue=queue)
    policy_store = MemoryPolicyStore()
    live_store = MemoryLiveStore()
    app = create_app(
        SETTINGS,
        bundle,
        scheduling_policy_store=policy_store,
        scheduling_live_store=live_store,
    )
    calendar = TidalCalendar.default_2026()
    reloader = CalendarReloader(
        StaticCalendarSource(calendar), initial_calendar=calendar, initial_version=1
    )
    settings = SETTINGS
    controller = WindowController(
        calendar,
        settings,
        phase=WindowPhase.OPEN,
        last_change=FIXED_NOW - timedelta(hours=1),
    )
    hyst = Hysteresis(
        theta_start=settings.theta_start,
        theta_stop=settings.theta_stop,
        stop_streak=1,
        start_streak=1,
    )
    launcher = FakeLauncher()
    loop = SchedulerLoop(
        settings,
        reloader,
        SchedulerRepos(
            tasks=MemorySchedulerTaskStore(task_repo),
            queue=queue,
            tenants=bundle.tenants,
            event_sink=MemoryEventSink(),
        ),
        launcher,
        None,
        MemoryGateStateStore(),
        Capacity(),
        Leader(),
        None,
        None,
        window_controller=controller,
        hysteresis=hyst,
        policy_store=policy_store,
        live_store=live_store,
    )
    return clock, bundle, app, loop, launcher, policy_store


async def gate_open(loop: SchedulerLoop, headroom: float = 0.6) -> None:
    from services.scheduler.window_state import WindowPhase as Phase

    await loop._gate_store.write(  # noqa: SLF001 - e2e fixture seeding
        HeadroomSnapshot(
            ts=FIXED_NOW,
            margins={"ttft_p99_s": headroom},
            headroom=headroom,
            window_open=True,
            admittable=True,
        ),
        Phase.OPEN,
    )


@asynccontextmanager
async def client_for(app):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


async def test_pause_edit_resume_and_live_flow() -> None:
    clock, bundle, app, loop, launcher, _store = build_stack()
    await seed_tenant(bundle, "t1", "emp1")
    emp = headers_for(SETTINGS, clock, "emp1", "t1")
    admin = headers_for(SETTINGS, clock, "admin", "tadmin", "platform-admin")
    await gate_open(loop)

    async with client_for(app) as api:
        submitted = await api.post("/api/v1/tasks", json=code_dev_payload(), headers=emp)
        assert submitted.status_code == 201
        task_id = submitted.json()["data"]["id"]

        # Platform admin pauses globally; the next cycle admits nothing.
        paused = await api.post(
            "/api/v1/admin/scheduling/pause", json={"global": True}, headers=admin
        )
        assert paused.status_code == 200
        report = await loop.run_once(FIXED_NOW)
        assert report.dispatched == ()
        assert launcher.launched == []

        live = await api.get("/api/v1/scheduling/live", headers=admin)
        assert live.status_code == 200
        body = live.json()["data"]
        assert body["paused"] is True
        assert body["policy_version"] == 1
        assert body["available_slots"] == 0
        assert body["queue_depth"] == 1

        # Edit bands + volume through the admin API (version 2).
        edited = await api.put(
            "/api/v1/admin/scheduling-policy",
            json={
                "priority_bands": [
                    {"name": "P0", "weight": 100.0, "match": {"priority_min": 90}},
                    {"name": "P2", "weight": 10.0, "match": {}},
                ],
                "task_type_defaults": {"code_dev": 1},
                "volume": {"admission_rate_per_cycle": 5, "batch_max": 5},
                "expected_version": 1,
            },
            headers=admin,
        )
        assert edited.status_code == 200
        assert edited.json()["data"]["version"] == 2
        # A partial volume edit must keep the pause state.
        assert edited.json()["data"]["volume"]["global_paused"] is True

        resumed = await api.post(
            "/api/v1/admin/scheduling/resume", json={"global": True}, headers=admin
        )
        assert resumed.status_code == 200
        assert resumed.json()["data"]["policy_version"] == 3

        report = await loop.run_once(FIXED_NOW + timedelta(seconds=5))
        assert report.dispatched == (task_id,)
        assert launcher.launched == [task_id]

        live = await api.get("/api/v1/scheduling/live", headers=admin)
        body = live.json()["data"]
        assert body["paused"] is False
        assert body["policy_version"] == 3
        assert body["admitted"] == 1
        assert body["source"] == "scheduler"


async def test_band_policy_changes_which_task_is_admitted_first() -> None:
    clock, bundle, app, loop, launcher, store = build_stack()
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    emp1 = headers_for(SETTINGS, clock, "emp1", "t1")
    emp2 = headers_for(SETTINGS, clock, "emp2", "t2")
    await gate_open(loop)

    from tidal.scheduling_policy import default_policy

    policy = default_policy(now=FIXED_NOW)
    custom = policy.model_copy(
        update={
            "priority_bands": (
                PriorityBand(name="P0", weight=100.0, match={"priority_min": 90}),
                PriorityBand(name="P2", weight=10.0, match={}),
            ),
            "volume": policy.volume.model_copy(
                update={"admission_rate_per_cycle": 1}
            ),
        }
    )
    await store.save(custom)

    async with client_for(app) as api:
        low = await api.post(
            "/api/v1/tasks", json=code_dev_payload(title="low"), headers=emp1
        )
        high = await api.post(
            "/api/v1/tasks",
            json=code_dev_payload(title="high", priority=95),
            headers=emp2,
        )
        assert low.status_code == high.status_code == 201
        report = await loop.run_once(FIXED_NOW)
        assert report.dispatched == (high.json()["data"]["id"],)
        assert low.json()["data"]["id"] not in launcher.launched