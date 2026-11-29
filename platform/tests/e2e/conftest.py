"""Shared fixtures and HTTP helpers for in-process end-to-end tests.

The stack is assembled from the real service components with the memory
adapters and a fake Kubernetes gateway, so these tests exercise the same
business code paths as production without any external dependency.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from services.wiring.memory_stack import FIXED_NOW, MemoryStack, build_memory_stack

CODE_DEV_PARAMS: dict[str, Any] = {
    "repo_url": "https://github.com/example/repo",
    "instruction": "make the flaky test deterministic",
}


def task_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_type": "code_dev",
        "title": "Fix the flaky test",
        "params": dict(CODE_DEV_PARAMS),
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 600,
    }
    payload.update(overrides)
    return payload


def asgi_client(app) -> AsyncClient:  # noqa: ANN001 - FastAPI app
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


@asynccontextmanager
async def client_for(app) -> AsyncIterator[AsyncClient]:  # noqa: ANN001
    async with asgi_client(app) as client:
        yield client


async def login(
    api: httpx.AsyncClient,
    uid: str = "u1",
    *,
    role: str = "employee",
    tenant_id: str | None = None,
) -> tuple[str, str]:
    """Dev login; returns ``(bearer_token, tenant_id)``."""

    response = await api.post(
        "/api/v1/auth/dev-token",
        json={"uid": uid, "role": role, "tenant_id": tenant_id},
    )
    assert response.status_code == 200, response.text
    token = response.json()["data"]["token"]
    me = await api.get(
        "/api/v1/auth/me", headers={"Authorization": f"Bearer {token}"}
    )
    assert me.status_code == 200, me.text
    return token, me.json()["data"]["tenant_id"]


def auth_headers(token: str, **extra: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", **extra}


async def submit(
    api: httpx.AsyncClient,
    token: str,
    *,
    idempotency_key: str | None = None,
    **overrides: Any,
) -> httpx.Response:
    headers = auth_headers(token)
    if idempotency_key is not None:
        headers["Idempotency-Key"] = idempotency_key
    return await api.post(
        "/api/v1/tasks", json=task_payload(**overrides), headers=headers
    )


async def submit_queued(
    api: httpx.AsyncClient,
    token: str,
    *,
    idempotency_key: str | None = None,
    **overrides: Any,
) -> str:
    response = await submit(
        api, token, idempotency_key=idempotency_key, **overrides
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]["id"]


async def admit(stack: MemoryStack, task_id: str) -> None:
    """Drive watchdog + scheduler until ``task_id`` is dispatched."""

    report = None
    for _ in range(4):
        await stack.run_watchdog()
        report = await stack.run_scheduler()
        if task_id in report.dispatched:
            return
    raise AssertionError(f"task {task_id} was not admitted: {report}")


async def run_to_running(stack: MemoryStack, task_id: str) -> None:
    await admit(stack, task_id)
    outcome = await stack.mark_job_running(task_id)
    assert outcome is not None


async def register_credential(
    api: httpx.AsyncClient,
    token: str,
    *,
    purpose: str = "git_push",
    host: str = "git.example.com",
    scope: dict[str, Any] | None = None,
    secret: str = "git-secret-0123456789",
) -> dict[str, Any]:
    response = await api.post(
        "/api/v1/credentials",
        json={
            "purpose": purpose,
            "host": host,
            "scope": scope or {"repo": "org/repo", "branch": "feature/*"},
            "secret": secret,
        },
        headers=auth_headers(token),
    )
    assert response.status_code == 201, response.text
    return response.json()["data"]


async def run_to_success(stack: MemoryStack, task_id: str) -> None:
    """Admit, run and complete a task, including a valid artifact manifest."""

    await run_to_running(stack, task_id)
    await stack.write_manifest(task_id)
    outcome = await stack.complete_job(task_id, exit_code=0)
    assert outcome is not None
    task = await stack.task_repo.get(task_id)
    assert task is not None and task.state.value == "SUCCEEDED"


@pytest.fixture
def stack() -> MemoryStack:
    return build_memory_stack()


@pytest.fixture
def fixed_now():
    return FIXED_NOW