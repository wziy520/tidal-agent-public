"""Fixtures for API server unit tests: fixed clock, memory bundle, client."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.jwt import issue_token
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.settings import APISettings
from tidal.models import QueueEntry, Task, TaskType, Tenant, TenantQuota, UsageRecord
from tidal.statemachine import TaskState

FIXED_NOW = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)  # 21:00 Asia/Shanghai
TEST_SECRET = "unit-test-secret-0123456789abcdef"


class FixedClock:
    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        self._now = now

    def advance(self, **kwargs: float) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


def make_settings(**overrides: Any) -> APISettings:
    values: dict[str, Any] = {
        "dev_auth": True,
        "dev_auth_secret": TEST_SECRET,
        # Deterministic unit tests run without an org directory/clearances.
        # Production defaults to enforce; explicit policy tests opt in.
        "policy_mode": "shadow",
        "submit_rate_per_min": 1000,
        "max_queue_depth_per_tenant": 1000,
        "cors_origins": ["http://localhost:5173"],
        "cost_cpu_hour": 0.0,
        "cost_per_1k_tokens": 0.0,
    }
    values.update(overrides)
    return APISettings(**values)


def code_dev_payload(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "task_type": "code_dev",
        "title": "Fix the flaky test",
        "params": {
            "repo_url": "https://github.com/example/repo",
            "instruction": "make the test deterministic",
        },
    }
    payload.update(overrides)
    return payload


@pytest.fixture
def clock() -> FixedClock:
    return FixedClock()


@pytest.fixture
def settings() -> APISettings:
    return make_settings()


@pytest.fixture
def bundle(clock: FixedClock):
    return memory_bundle(clock=clock.now)


@pytest.fixture
def app(settings: APISettings, bundle):
    return create_app(settings, bundle)


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as http_client:
        yield http_client


def headers_for(
    settings: APISettings,
    clock: FixedClock,
    uid: str,
    tenant_id: str,
    role: str = "employee",
    scopes: tuple[str, ...] | None = None,
) -> dict[str, str]:
    token, _ = issue_token(
        settings,
        uid=uid,
        tenant_id=tenant_id,
        role=role,
        now=clock.now(),
        scopes=scopes,
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def auth(clock: FixedClock, settings: APISettings):
    def _auth(
        uid: str,
        tenant_id: str,
        role: str = "employee",
        scopes: tuple[str, ...] | None = None,
    ) -> dict[str, str]:
        return headers_for(settings, clock, uid, tenant_id, role, scopes)

    return _auth


async def seed_tenant(
    bundle,
    tenant_id: str,
    owner_uid: str,
    *,
    kind: str = "employee",
    status: str = "active",
    quota: TenantQuota | None = None,
) -> Tenant:
    now = bundle.clock()
    prefix = "tidal-u" if kind == "employee" else "tidal-t"
    tenant = Tenant(
        id=tenant_id,
        owner_uid=owner_uid,
        display_name=tenant_id,
        kind=kind,
        namespace=f"{prefix}-{owner_uid}",
        quota=quota or TenantQuota(),
        created_at=now,
    )
    await bundle.tenants.save(tenant)
    await bundle.tenant_meta.set_status(tenant_id, status)
    return tenant


async def seed_task(
    bundle,
    *,
    tenant_id: str,
    owner_uid: str,
    task_id: str | None = None,
    state: TaskState = TaskState.QUEUED,
    task_type: TaskType = TaskType.CODE_DEV,
    created_at: datetime | None = None,
    priority: int = 50,
    params: dict[str, Any] | None = None,
) -> Task:
    now = bundle.clock()
    created = created_at or now
    terminal = {TaskState.SUCCEEDED, TaskState.FAILED, TaskState.CANCELLED, TaskState.EXPIRED}
    task = Task(
        id=task_id or uuid.uuid4().hex,
        tenant_id=tenant_id,
        owner_uid=owner_uid,
        task_type=task_type,
        title=f"task {task_id or ''}".strip(),
        params=params or {"instruction": "x", "repo_url": "https://github.com/e/r"},
        priority=priority,
        state=state,
        created_at=created,
        updated_at=created,
        queued_at=created if state is not TaskState.DRAFT else None,
        started_at=created if state in {TaskState.RUNNING, TaskState.CHECKPOINTED} else None,
        finished_at=created if state in terminal else None,
    )
    await bundle.tasks.save(task)
    if state is TaskState.QUEUED:
        await bundle.queue.enqueue(
            QueueEntry(
                task_id=task.id,
                tenant_id=tenant_id,
                priority=priority,
                enqueue_seq=int(created.timestamp()),
                queued_at=created,
                est_cpu=task.est_cpu,
                est_mem_gb=task.est_mem_gb,
            )
        )
    return task


async def seed_usage(
    bundle,
    tenant_id: str,
    *,
    tokens: int = 0,
    cpu_seconds: float = 0.0,
    task_id: str = "usage-task",
    ts: datetime | None = None,
    tokens_in: int | None = None,
    tokens_out: int = 0,
) -> UsageRecord:
    split_in = tokens if tokens_in is None else tokens_in
    record = UsageRecord(
        tenant_id=tenant_id,
        task_id=task_id,
        ts=ts or bundle.clock(),
        tokens=tokens,
        tokens_in=split_in,
        tokens_out=tokens_out,
        cpu_seconds=cpu_seconds,
    )
    await bundle.usage.record(record)
    return record


async def seed_rbac_world(bundle) -> dict[str, Any]:
    """Two employee tenants plus an admin tenant and a task in each."""
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    await seed_tenant(bundle, "tadmin", "admin1")
    await seed_tenant(bundle, "taud", "auditor1")
    task1 = await seed_task(bundle, tenant_id="t1", owner_uid="emp1")
    task2 = await seed_task(bundle, tenant_id="t2", owner_uid="emp2")
    return {"task1": task1, "task2": task2}