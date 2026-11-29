"""Real HTTP main chain: scheduler RunnerJobLauncher -> runner job-control app.

The memory stack uses an in-process fake launcher; this test wires the *real*
scheduler HTTP client to the *real* runner FastAPI app over
``httpx.ASGITransport`` so the launch/cancel/drain contract is exercised end to
end (route paths, auth, payload shape, rendered K8s objects).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from services.runner.app import RunnerServices, create_app
from services.runner.auth import TokenValidator
from services.runner.jobs import JobControlService
from services.runner.launcher import KubernetesJobLauncher
from services.runner.renders.context import RenderConfig
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.sandbox import SandboxPreflight
from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySchedulerTaskStore,
)
from services.scheduler.dispatch import Dispatcher
from services.scheduler.fence import FenceGuard
from services.scheduler.launcher import RunnerJobLauncher
from services.scheduler.loop import SchedulerLoop
from services.scheduler.ports import SchedulerRepos
from services.scheduler.window_state import (
    CalendarReloader,
    StaticCalendarSource,
    WindowController,
    WindowPhase,
)
from tests.conftest import FIXED_NOW, make_entry, make_task, make_tenant
from tidal.adapters.memory import MemoryEventSink, MemoryTaskRepo, MemoryTenantRepo
from tidal.calendar import TidalCalendar
from tidal.config import TidalSettings
from tidal.errors import UpstreamError
from tidal.headroom import Hysteresis
from tidal.models import HeadroomSnapshot
from tidal.statemachine import TaskState

SECRET = "http-job-control-secret-0123456789"
IMAGE = "registry.internal/tidal/agent-runtime@sha256:" + "a" * 64


class HttpK8sGateway:
    """Micro Kubernetes gateway: enough for render/launch/drain assertions."""

    def __init__(self) -> None:
        self.applied: list[dict[str, Any]] = []
        self.jobs: dict[tuple[str, str], dict[str, Any]] = {}
        self.deleted_jobs: list[tuple[str, str]] = []
        self.annotated: list[tuple[str, str, dict[str, str]]] = []

    async def server_side_apply(
        self, obj: dict[str, Any], field_manager: str = "tidal-runner"
    ) -> dict[str, Any]:
        del field_manager
        self.applied.append(obj)
        if obj.get("kind") == "Job":
            meta = obj["metadata"]
            self.jobs[(meta["namespace"], meta["name"])] = obj
        return obj

    async def get_job(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self.jobs.get((namespace, name))

    async def delete_job(
        self, namespace: str, name: str, propagation: str = "Background"
    ) -> None:
        del propagation
        self.deleted_jobs.append((namespace, name))
        self.jobs.pop((namespace, name), None)

    async def annotate_job(
        self, namespace: str, name: str, annotations: dict[str, str]
    ) -> None:
        self.annotated.append((namespace, name, dict(annotations)))

    async def list_pods_by_job(
        self, namespace: str, job_name: str
    ) -> list[dict[str, Any]]:
        del namespace, job_name
        return []

    async def delete_pod(
        self, namespace: str, name: str, grace_period_s: int
    ) -> None:
        del namespace, name, grace_period_s

    async def runtimeclass_exists(self, name: str) -> bool:
        return name == "gvisor"

    async def count_nodes(self, label_selector: str) -> int:
        del label_selector
        return 5


class FixedCapacity:
    async def snapshot(self):
        from services.scheduler.ports import CapacitySnapshot

        return CapacitySnapshot(
            node_count=10,
            allocatable_cpu=100.0,
            allocatable_mem_gb=200.0,
            agent_cpu_budget=100.0,
        )


def _runner_app(gateway: HttpK8sGateway, meta_repo, task_repo, validator):
    launcher = KubernetesJobLauncher(
        gateway=gateway,
        repo=meta_repo,
        render_cfg=RenderConfig(image=IMAGE),
        sandbox=SandboxPreflight(gateway),
        clock=lambda: FIXED_NOW,
    )
    return create_app(
        RunnerServices(
            token_validator=validator,
            job_control=JobControlService(launcher, meta_repo),
            task_repo=task_repo,
        )
    )


def _scheduler_loop(launcher: RunnerJobLauncher, tasks, queue, tenants):
    settings = TidalSettings(ramp_up_s=0, start_streak=1, stop_streak=1, min_state_s=0)
    calendar = TidalCalendar.default_2026()
    reloader = CalendarReloader(
        StaticCalendarSource(calendar), initial_calendar=calendar, initial_version=1
    )
    controller = WindowController(
        calendar,
        settings,
        phase=WindowPhase.OPEN,
        last_change=FIXED_NOW - timedelta(hours=1),
    )
    hysteresis = Hysteresis(
        theta_start=settings.theta_start,
        theta_stop=settings.theta_stop,
        stop_streak=1,
        start_streak=1,
    )
    gate_store = MemoryGateStateStore()
    return SchedulerLoop(
        settings,
        reloader,
        SchedulerRepos(
            tasks=tasks,
            queue=queue,
            tenants=tenants,
            event_sink=MemoryEventSink(),
        ),
        launcher,
        None,
        gate_store,
        FixedCapacity(),
        None,
        None,
        None,
        window_controller=controller,
        hysteresis=hysteresis,
        fence_guard=FenceGuard(None),
    ), gate_store


async def _gate(gate_store: MemoryGateStateStore) -> None:
    await gate_store.write(
        HeadroomSnapshot(
            ts=FIXED_NOW,
            margins={"ttft_p99_s": 0.8},
            headroom=0.8,
            window_open=True,
            admittable=True,
        ),
        WindowPhase.OPEN,
    )


async def test_scheduler_launches_cancels_and_drains_over_real_http() -> None:
    gateway = HttpK8sGateway()
    meta_repo = MemoryRunMetadataRepo()
    task_repo = MemoryTaskRepo()
    validator = TokenValidator(SECRET, clock=lambda: FIXED_NOW)
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    tenant = make_tenant(id=task.tenant_id)
    await task_repo.save(task)

    runner_app = _runner_app(gateway, meta_repo, task_repo, validator)
    async with AsyncClient(
        transport=ASGITransport(app=runner_app), base_url="http://runner"
    ) as http:
        launcher = RunnerJobLauncher(
            "http://runner",
            client=http,
            token_provider=lambda: validator.issue(
                "service:scheduler", "platform", role="service"
            ),
        )
        tasks = MemorySchedulerTaskStore()
        queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
        tenants = MemoryTenantRepo()
        await tasks.save(task)
        await tenants.save(tenant)
        await queue.enqueue(make_entry(task_id=task.id))
        loop, gate_store = _scheduler_loop(launcher, tasks, queue, tenants)
        await _gate(gate_store)

        report = await loop.run_once(FIXED_NOW)
        assert report.dispatched == (task.id,), report
        job_name = f"tidal-{task.id[:8]}"
        assert (await tasks.get(task.id)).state.value == "ADMITTED"
        assert [obj["kind"] for obj in gateway.applied] == ["ConfigMap", "Job"]
        job = gateway.applied[1]
        assert job["metadata"]["name"] == job_name
        assert job["metadata"]["namespace"] == tenant.namespace
        assert job["metadata"]["labels"]["tidal.io/trust"] == "untrusted"
        assert job["spec"]["template"]["spec"]["runtimeClassName"] == "gvisor"
        meta = await meta_repo.get(task.id)
        assert meta is not None and meta.job_name == job_name

        await launcher.signal_drain(job_name)
        assert gateway.annotated and gateway.annotated[0][1] == job_name

        await launcher.cancel(job_name)
        assert gateway.deleted_jobs == [(tenant.namespace, job_name)]

        # Runner confirms "already gone" with 200, so the scheduler treats a
        # second cancel as success instead of an UpstreamError.
        meta_repo.tasks.clear()
        await launcher.cancel(job_name)
        await launcher.signal_drain(job_name)


async def test_launch_404_is_upstream_error_and_rolls_back() -> None:
    from fastapi import FastAPI

    empty = FastAPI()  # no /internal/v1/jobs route at all
    task = make_task(state=TaskState.QUEUED, queued_at=FIXED_NOW)
    tasks = MemorySchedulerTaskStore()
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    tenants = MemoryTenantRepo()
    await tasks.save(task)
    await tenants.save(make_tenant(id=task.tenant_id))
    await queue.enqueue(make_entry(task_id=task.id))
    async with AsyncClient(
        transport=ASGITransport(app=empty), base_url="http://runner"
    ) as http:
        launcher = RunnerJobLauncher("http://runner", client=http)
        with pytest.raises(UpstreamError):
            await launcher.launch(task, make_tenant(id=task.tenant_id))
        report = await Dispatcher(
            tasks,
            queue,
            tenants,
            launcher,
            MemoryEventSink(),
        ).dispatch([task.id], FIXED_NOW)
    assert report.rolled_back == (task.id,)
    assert (await tasks.get(task.id)).state is TaskState.QUEUED