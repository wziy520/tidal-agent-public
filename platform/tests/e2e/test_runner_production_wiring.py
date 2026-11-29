"""E2E: production runner assembly drives launch → heartbeat → complete.

The composition root is the real :func:`build_production_runtime`; only the
infrastructure edges are recording fakes (Kubernetes gateway, Redis, S3
reader, presigner, PG session).  This proves the scheduler's HTTP job-control
contract reaches a real launcher/reconciler instead of an empty
``RunnerServices()``.
"""

from __future__ import annotations

import json

import httpx
from httpx import ASGITransport

from services.runner.app import create_app
from tests.conftest import make_task, make_tenant
from tests.unit.runner.conftest import (
    FIXED_NOW,
    TASK_ID,
    job_complete,
    pod_dict,
)
from tests.unit.runner_assembly.conftest import (
    build_runtime,
    make_service_token,
    make_task_token,
)
from tidal.statemachine import TaskState


def _task():
    return make_task(
        id=TASK_ID,
        tenant_id="tenant-1",
        owner_uid="u-1",
        state=TaskState.ADMITTED,
        params={"prompt": "upgrade the dependency"},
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


def _manifest(task) -> bytes:
    return json.dumps(
        {
            "task_id": task.id,
            "tenant_id": task.tenant_id,
            "handler": task.task_type.value,
            "files": [],
            "created_at": FIXED_NOW.isoformat(),
        }
    ).encode()


async def test_scheduler_launch_heartbeat_complete_over_http() -> None:
    completed: list = []

    async def terminal_hook(task) -> None:
        completed.append(task)

    bundle = build_runtime(terminal_hook=terminal_hook)
    task = _task()
    tenant = _tenant()
    await bundle.tasks.save(task)
    manifest_uri = (
        f"s3://tidal-artifacts/tenants/{task.tenant_id}/{task.id}"
        "/artifacts/manifest.json"
    )
    bundle.reader.objects[manifest_uri] = _manifest(task)

    app = create_app(bundle.services)
    service_headers = {"Authorization": f"Bearer {make_service_token()}"}
    task_headers = {
        "Authorization": f"Bearer {make_task_token(task.id, task.tenant_id)}"
    }
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        launched = await client.post(
            "/internal/v1/jobs",
            json={
                "task": task.model_dump(mode="json"),
                "tenant": tenant.model_dump(mode="json"),
            },
            headers=service_headers,
        )
        assert launched.status_code == 201, launched.text
        job_name = launched.json()["job_name"]
        assert any(
            obj.get("kind") == "Job"
            for _key, obj in bundle.gateway.objects.items()
        )

        heartbeat = await client.post(
            "/internal/v1/heartbeat",
            json={
                "task_id": task.id,
                "step": 3,
                "checkpoint_step": 1,
                "ts": "2026-11-22T12:00:00+00:00",
            },
            headers=task_headers,
        )
        assert heartbeat.status_code == 200, heartbeat.text
        assert heartbeat.json()["drain"] is False

        presigned = await client.post(
            "/internal/v1/artifacts/presign",
            json={
                "task_id": task.id,
                "tenant_id": task.tenant_id,
                "key": "artifacts/result.json",
                "method": "PUT",
                "size": 32,
            },
            headers=task_headers,
        )
        assert presigned.status_code == 200, presigned.text

        ready = await client.get("/readyz")
        assert ready.status_code == 200

    # Simulate the Job completing; the real reconciler writes the terminal state.
    pod = pod_dict(0, job_name_value=job_name)
    pod["metadata"]["namespace"] = tenant.namespace
    bundle.gateway.pods = [pod]
    job = job_complete()
    job["metadata"]["namespace"] = tenant.namespace
    outcome = await bundle.runtime.reconciler.on_job_event("MODIFIED", job)
    assert outcome is not None
    stored = await bundle.tasks.get(task.id)
    assert stored is not None and stored.state is TaskState.SUCCEEDED
    assert stored.result_uri == manifest_uri
    assert [event.to_state for event in bundle.sink.events][-1] is TaskState.SUCCEEDED
    assert len(completed) == 1 and completed[0].state is TaskState.SUCCEEDED
    # Successful Jobs are left to their TTL (no eager deletion).
    assert any(
        obj.get("kind") == "Job" for _key, obj in bundle.gateway.objects.items()
    )

    await bundle.runtime.shutdown(grace_s=0)


async def test_launch_with_non_service_token_is_rejected() -> None:
    bundle = build_runtime()
    task = _task()
    tenant = _tenant()
    await bundle.tasks.save(task)
    app = create_app(bundle.services)
    async with httpx.AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/internal/v1/jobs",
            json={
                "task": task.model_dump(mode="json"),
                "tenant": tenant.model_dump(mode="json"),
            },
            headers={
                "Authorization": f"Bearer {make_task_token(task.id, task.tenant_id)}"
            },
        )
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "forbidden"