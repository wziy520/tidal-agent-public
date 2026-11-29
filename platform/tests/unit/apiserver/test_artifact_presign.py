"""Artifact download URLs are presigned when storage is configured."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
)

RESULT_URI = "s3://tidal-artifacts/t1/task-presign/out.md"


def _settings(**overrides):
    values = {
        "s3_endpoint": "https://objects.corp.example",
        "s3_bucket": "tidal-artifacts",
        "s3_access_key": "AKIAEXAMPLE",
        "s3_secret_key": "secret-example-key",
        "s3_region": "cn-north-1",
    }
    values.update(overrides)
    return make_settings(**values)


async def _app_with_task(clock, settings):
    bundle = memory_bundle(clock=clock.now)
    await seed_tenant(bundle, "t1", "u1")
    task = await seed_task(bundle, tenant_id="t1", owner_uid="u1", task_id="task-presign")
    await bundle.tasks.save(task.model_copy(update={"result_uri": RESULT_URI}))
    return create_app(settings, bundle)


async def test_sign_returns_presigned_https_url(clock):
    settings = _settings()
    app = await _app_with_task(clock, settings)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            "/api/v1/tasks/task-presign/artifacts/sign",
            params={"path": "out.md"},
            headers=headers_for(settings, clock, "u1", "t1"),
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["presigned"] is True
    assert data["url"].startswith(
        "https://objects.corp.example/tidal-artifacts/t1/task-presign/out.md?"
    )
    assert "X-Amz-Signature=" in data["url"]
    assert "X-Amz-Expires=900" in data["url"]


async def test_sign_degrades_to_raw_uri_without_credentials(clock):
    settings = make_settings()
    app = await _app_with_task(clock, settings)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        response = await client.get(
            "/api/v1/tasks/task-presign/artifacts/sign",
            params={"path": "out.md"},
            headers=headers_for(settings, clock, "u1", "t1"),
        )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["presigned"] is False
    assert data["url"] == RESULT_URI