"""Production runner assembly: no None dependencies, fail-closed configuration."""

from __future__ import annotations

import httpx
import pytest
from httpx import ASGITransport

from services.policy.client import PolicyClient
from services.runner.app import create_app
from services.runner.namespace_pool import PooledNamespacePool
from services.runner.repositories import MemoryRunMetadataRepo
from services.runner.repositories_pg import PgRunMetadataRepo
from services.wiring.production import (
    S3Presigner,
    StaticNamespacePool,
    UnavailablePolicyClient,
    build_production_runner,
)
from tests.unit.runner_assembly.conftest import (
    FakeCloser,
    FakeMetaRepo,
    make_service_token,
    make_settings,
    make_tidal,
)
from tidal.adapters.memory import MemoryTaskRepo
from tidal.errors import AuthError, ForbiddenError, ValidationError


def test_production_runner_has_no_none_dependencies(runtime_bundle) -> None:
    services = runtime_bundle.services
    assert services.production is True
    assert services.missing_production_dependencies() == ()
    assert isinstance(services.namespace_pool, PooledNamespacePool)
    assert services.namespace_pool.inner is not None
    assert isinstance(services.policy_client, PolicyClient)
    assert services.ready_dependencies
    assert all(services.ready_dependencies.values())
    assert isinstance(runtime_bundle.runtime.meta_repo, FakeMetaRepo)


def test_production_runner_rejects_memory_repositories() -> None:
    with pytest.raises(ValidationError):
        build_production_runner(
            make_settings(),
            tidal=make_tidal(),
            repositories={"tasks": MemoryTaskRepo(), "meta": MemoryRunMetadataRepo()},
        )


def test_production_runner_rejects_memory_mode() -> None:
    with pytest.raises(ValidationError):
        build_production_runner(make_settings(mode="memory"), tidal=make_tidal())


def test_production_runner_requires_pinned_image() -> None:
    with pytest.raises(ValidationError):
        build_production_runner(
            make_settings(image="registry.internal/tidal/agent-runtime:latest"),
            tidal=make_tidal(),
        )


def test_production_runner_requires_token_secret() -> None:
    with pytest.raises(AuthError):
        build_production_runner(
            make_settings(dev_auth_secret=""),
            tidal=make_tidal(dev_auth_secret=""),
            repositories={"tasks": object(), "meta": object()},
            event_sink=object(),
        )


def test_production_runner_requires_pg_without_injection() -> None:
    with pytest.raises(ValidationError):
        build_production_runner(
            make_settings(),
            tidal=make_tidal(pg_dsn=""),
            gateway=object(),
            redis=object(),
            presigner=object(),
            artifact_reader=object(),
        )


def test_fail_closed_policy_bridge_and_static_namespace_pool() -> None:
    pool = StaticNamespacePool()

    class Tenant:
        namespace = "tidal-u-1"

    assert pool.namespace_for(Tenant()) == "tidal-u-1"
    with pytest.raises(ForbiddenError):
        import asyncio

        asyncio.run(UnavailablePolicyClient().decide(object()))


def test_s3_presigner_produces_signed_urls() -> None:
    from datetime import UTC, datetime

    now = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    signer = S3Presigner(
        "http://minio:9000",
        "tidal-artifacts",
        access_key="ak",
        secret_key="sk",
        region="us-east-1",
        ttl_s=900,
        clock=lambda: now,
    )
    import asyncio

    url = asyncio.run(signer.presign_put("tidal-artifacts/tenants/1/t/a.bin", 10, 900))
    assert url.startswith("http://minio:9000/tidal-artifacts/tenants/1/t/a.bin?")
    assert "X-Amz-Signature=" in url and "X-Amz-Expires=900" in url
    unsigned = S3Presigner("http://minio:9000", "tidal-artifacts")
    plain = asyncio.run(unsigned.presign_get("tidal-artifacts/tenants/1/t/a.bin", 60))
    assert plain == "http://minio:9000/tidal-artifacts/tenants/1/t/a.bin"


async def test_scheduler_http_job_control_round_trip(runtime_bundle) -> None:
    from tests.conftest import make_task, make_tenant
    from tidal.statemachine import TaskState

    task = make_task(state=TaskState.ADMITTED)
    tenant = make_tenant(id=task.tenant_id)
    await runtime_bundle.tasks.save(task)
    app = create_app(runtime_bundle.services)
    headers = {"Authorization": f"Bearer {make_service_token()}"}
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
            headers=headers,
        )
        assert launched.status_code == 201, launched.text
        job_name = launched.json()["job_name"]
        assert job_name == f"tidal-{task.id[:8]}"

        cancelled = await client.post(
            f"/internal/v1/jobs/{job_name}/cancel", headers=headers
        )
        assert cancelled.status_code == 200, cancelled.text
        assert cancelled.json()["already_gone"] is False

        drained = await client.post(
            f"/internal/v1/jobs/{job_name}/drain", headers=headers
        )
        assert drained.status_code == 200
        assert runtime_bundle.gateway.annotated

        from tests.unit.runner_assembly.conftest import make_task_token

        task_token = make_task_token(task.id, task.tenant_id)
        heartbeat = await client.post(
            "/internal/v1/heartbeat",
            json={
                "task_id": task.id,
                "step": 1,
                "checkpoint_step": 0,
                "ts": "2026-11-22T12:00:00+00:00",
            },
            headers={"Authorization": f"Bearer {task_token}"},
        )
        assert heartbeat.status_code == 200, heartbeat.text
        assert heartbeat.json()["drain"] is False

        presigned = await client.post(
            "/internal/v1/artifacts/presign",
            json={
                "task_id": task.id,
                "tenant_id": task.tenant_id,
                "key": "artifacts/a.txt",
                "method": "PUT",
                "size": 10,
            },
            headers={"Authorization": f"Bearer {task_token}"},
        )
        assert presigned.status_code == 200, presigned.text
        assert "artifacts.local" in presigned.json()["url"]

        ready = await client.get("/readyz")
        assert ready.status_code == 200
        assert set(ready.json()["dependencies"]) >= {
            "pg",
            "redis",
            "kubernetes",
            "object_store",
        }


async def test_production_assembly_rejects_task_tokens_for_job_control(
    runtime_bundle,
) -> None:
    from tests.conftest import make_task, make_tenant
    from tests.unit.runner_assembly.conftest import make_task_token
    from tidal.statemachine import TaskState

    task = make_task(state=TaskState.ADMITTED)
    tenant = make_tenant(id=task.tenant_id)
    await runtime_bundle.tasks.save(task)
    app = create_app(runtime_bundle.services)
    token = make_task_token(task.id, task.tenant_id)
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
            headers={"Authorization": f"Bearer {token}"},
        )
        assert response.status_code == 403


async def test_graceful_shutdown_drains_and_closes(runtime_bundle) -> None:
    from tests.conftest import make_task, make_tenant
    from tidal.statemachine import TaskState

    task = make_task(state=TaskState.ADMITTED)
    tenant = make_tenant(id=task.tenant_id)
    await runtime_bundle.tasks.save(task)
    await runtime_bundle.runtime.launcher.launch(task, tenant)
    closer = FakeCloser()
    runtime_bundle.runtime.resources = (closer,)
    await runtime_bundle.runtime.start()
    await runtime_bundle.runtime.shutdown(grace_s=0)
    assert runtime_bundle.gateway.annotated  # drain annotated the Job
    assert closer.closed is True
    assert runtime_bundle.runtime._informer_task is None


async def test_pg_run_metadata_repository_is_used_by_default() -> None:
    from services.runner.repositories_pg import build_runner_repositories

    class Factory:
        pass

    repos = build_runner_repositories(Factory())  # type: ignore[arg-type]
    assert isinstance(repos["meta"], PgRunMetadataRepo)

def test_runner_main_build_app_attaches_runtime(runtime_bundle) -> None:
    from services.runner import main as runner_main

    app = runner_main.build_app(runtime_bundle.runtime)
    assert app.state.runtime is runtime_bundle.runtime


def test_memory_runner_services_require_explicit_secret() -> None:
    from services.runner import main as runner_main

    with pytest.raises(ValidationError):
        runner_main.build_memory_runner_services(make_settings(mode="memory", dev_auth_secret=""))
    services = runner_main.build_memory_runner_services(make_settings(mode="memory"))
    assert services.production is False
    assert services.missing_production_dependencies() == ()
