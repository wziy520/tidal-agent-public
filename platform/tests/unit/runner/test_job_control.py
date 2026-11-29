"""Runner job-control API: launch/cancel/drain, auth binding and already-gone."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from services.runner.app import RunnerServices, create_app
from services.runner.auth import TokenValidator
from services.runner.drain import DrainController
from services.runner.jobs import JobControlService
from services.runner.launcher import KubernetesJobLauncher
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.sandbox import SandboxPreflight
from tests.unit.runner.conftest import InMemoryRedis
from tidal.adapters.memory import MemoryTaskRepo

SECRET = "job-control-secret-0123456789abcdef"


def _build_app(fake_k8s, render_config, fixed_now, task_repo):
    meta_repo = MemoryRunMetadataRepo()
    launcher = KubernetesJobLauncher(
        gateway=fake_k8s,
        repo=meta_repo,
        render_cfg=render_config,
        sandbox=SandboxPreflight(fake_k8s),
        clock=lambda: fixed_now,
        namespace_for=lambda tenant: tenant.namespace,
    )
    validator = TokenValidator(SECRET, clock=lambda: fixed_now)
    app = create_app(
        RunnerServices(
            token_validator=validator,
            job_control=JobControlService(launcher, meta_repo),
            drain=DrainController(
                launcher, meta_repo, InMemoryRedis(), clock=lambda: fixed_now
            ),
            task_repo=task_repo,
        )
    )
    return app, validator, meta_repo, launcher


def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://runner",
    )


def _service_token(validator: TokenValidator) -> str:
    return validator.issue("service:scheduler", "platform", role="service")


@pytest.fixture
async def apps(fake_k8s, render_config, fixed_now, task):
    task_repo = MemoryTaskRepo()
    await task_repo.save(task)
    return _build_app(fake_k8s, render_config, fixed_now, task_repo)


async def _launch(client, validator, task, tenant, token=None):
    return await client.post(
        "/internal/v1/jobs",
        json={
            "task": task.model_dump(mode="json"),
            "tenant": tenant.model_dump(mode="json"),
        },
        headers={"Authorization": f"Bearer {token or _service_token(validator)}"},
    )


async def test_launch_service_token_creates_job_and_metadata(
    apps, fake_k8s, task
) -> None:
    app, validator, meta_repo, _launcher = apps
    tenant = _tenant_for(task)
    async with _client(app) as client:
        response = await _launch(client, validator, task, tenant)
    assert response.status_code == 201, response.text
    assert response.json()["data"]["job_name"] == "tidal-7f3c9a1b"
    assert [obj["kind"] for _fm, obj in fake_k8s.applied] == ["ConfigMap", "Job"]
    job = fake_k8s.applied[1][1]
    assert job["metadata"]["labels"]["tidal.io/trust"] == "untrusted"
    assert job["spec"]["template"]["spec"]["runtimeClassName"] == "gvisor"
    meta = await meta_repo.get(task.id)
    assert meta is not None and meta.job_name == "tidal-7f3c9a1b"


async def test_launch_requires_platform_service_token(apps, task) -> None:
    app, validator, _meta, _launcher = apps
    tenant = _tenant_for(task)
    body = {
        "task": task.model_dump(mode="json"),
        "tenant": tenant.model_dump(mode="json"),
    }
    async with _client(app) as client:
        missing = await client.post("/internal/v1/jobs", json=body)
        task_token = validator.issue(task.id, task.tenant_id)
        forbidden = await _launch(client, validator, task, tenant, token=task_token)
    assert missing.status_code == 401
    assert forbidden.status_code == 403


async def test_launch_rejects_task_tenant_mismatch(apps, task) -> None:
    app, validator, _meta, _launcher = apps
    wrong = _tenant_for(task).model_copy(update={"id": "other-tenant"})
    async with _client(app) as client:
        response = await _launch(client, validator, task, wrong)
    assert response.status_code == 400


async def test_cancel_and_drain_bind_task_token_to_job(apps, task) -> None:
    app, validator, _meta, _launcher = apps
    tenant = _tenant_for(task)
    token = validator.issue(task.id, task.tenant_id)
    async with _client(app) as client:
        assert (await _launch(client, validator, task, tenant)).status_code == 201
        cancelled = await client.post(
            "/internal/v1/jobs/tidal-7f3c9a1b/cancel",
            headers={"Authorization": f"Bearer {token}"},
        )
        drained = await client.post(
            "/internal/v1/jobs/tidal-7f3c9a1b/drain",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["already_gone"] is False
    assert drained.status_code == 200, drained.text
    assert cancelled.json()["data"]["job_name"] == "tidal-7f3c9a1b"


@pytest.mark.parametrize(
    "sub,tenant_id",
    [("f" * 32, "10086"), ("7f3c9a1b" + "0" * 24, "tenant-other")],
)
async def test_cancel_rejects_cross_task_or_cross_tenant_token(
    apps, task, sub, tenant_id
) -> None:
    app, validator, _meta, _launcher = apps
    async with _client(app) as client:
        assert (
            await _launch(client, validator, task, _tenant_for(task))
        ).status_code == 201
        bad = validator.issue(sub, tenant_id)
        response = await client.post(
            "/internal/v1/jobs/tidal-7f3c9a1b/cancel",
            headers={"Authorization": f"Bearer {bad}"},
        )
    assert response.status_code == 403


async def test_cancel_and_drain_unknown_job_confirm_already_gone(apps) -> None:
    app, validator, _meta, _launcher = apps
    token = _service_token(validator)
    async with _client(app) as client:
        cancelled = await client.post(
            "/internal/v1/jobs/tidal-gone/cancel",
            headers={"Authorization": f"Bearer {token}"},
        )
        drained = await client.post(
            "/internal/v1/jobs/tidal-gone/drain",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert cancelled.status_code == 200
    assert cancelled.json()["data"]["already_gone"] is True
    assert drained.status_code == 200
    assert drained.json()["data"]["already_gone"] is True


async def test_legacy_task_drain_binds_sub_and_tenant(apps, task) -> None:
    app, validator, _meta, _launcher = apps
    tenant = _tenant_for(task)
    good = validator.issue(task.id, task.tenant_id)
    bad_tenant = validator.issue(task.id, "tenant-other")
    async with _client(app) as client:
        await _launch(client, validator, task, tenant)
        drained = await client.post(
            f"/internal/v1/tasks/{task.id}/drain",
            json={"reason": "test", "deadline_s": 60},
            headers={"Authorization": f"Bearer {good}"},
        )
        forbidden = await client.post(
            f"/internal/v1/tasks/{task.id}/drain",
            json={"reason": "test", "deadline_s": 60},
            headers={"Authorization": f"Bearer {bad_tenant}"},
        )
    assert drained.status_code == 200, drained.text
    assert drained.json()["data"]["drained"] is True
    assert forbidden.status_code == 403


def _tenant_for(task):
    from tests.conftest import make_tenant

    return make_tenant(
        id=task.tenant_id,
        owner_uid=task.owner_uid,
        namespace=f"tidal-u-{task.tenant_id}",
    )