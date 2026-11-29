"""E4 e2e: scheduler's HTTP JobLauncher drives the real production runner app."""

from __future__ import annotations

import httpx
from httpx import ASGITransport

from services.runner.app import create_app
from services.scheduler.launcher import RunnerJobLauncher
from tests.conftest import make_task, make_tenant
from tests.unit.runner.conftest import FIXED_NOW
from tests.unit.runner_assembly.conftest import build_runtime, make_service_token
from tidal.statemachine import TaskState


def _task():
    return make_task(
        id="task-http-1",
        tenant_id="tenant-1",
        owner_uid="u-1",
        state=TaskState.ADMITTED,
        params={"prompt": "ship it"},
        created_at=FIXED_NOW,
        updated_at=FIXED_NOW,
    )


def _tenant():
    return make_tenant(
        id="tenant-1",
        owner_uid="u-1",
        namespace="tidal-u-tenant-1",
        created_at=FIXED_NOW,
    )


async def test_scheduler_launch_and_cancel_over_runner_http() -> None:
    bundle = build_runtime()
    task, tenant = _task(), _tenant()
    await bundle.tasks.save(task)
    app = create_app(bundle.services)

    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://runner",
    ) as client:
        launcher = RunnerJobLauncher(
            "http://runner", client=client, token=make_service_token()
        )
        job_name = await launcher.launch(task, tenant)
        assert job_name
        applied_kinds = [obj["kind"] for _manager, obj in bundle.gateway.applied]
        assert "ConfigMap" in applied_kinds and "Job" in applied_kinds

        await launcher.signal_drain(job_name)
        assert bundle.gateway.annotated
        await launcher.cancel(job_name)
        assert bundle.gateway.deleted_jobs

    meta = await bundle.meta.get(task.id)
    assert meta is not None and meta.job_name == job_name
    assert meta.attempt == 1