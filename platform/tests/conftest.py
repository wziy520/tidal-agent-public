"""Shared fixtures for TidalAgent tests.

The domain core is clock-injected: tests never rely on the wall clock.  The
default fixed instant is 2026-11-20 21:00 Asia/Shanghai (a Friday evening
inside the tidal window), matching the spec's FIXED_NOW.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import pytest

FIXED_NOW = datetime(2026, 11, 20, 21, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
UTC_NOW = FIXED_NOW.astimezone(ZoneInfo("UTC"))


class FakeClock:
    """Deterministic, mutable test clock."""

    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self._now = now

    def now(self) -> datetime:
        return self._now

    def set(self, now: datetime) -> None:
        self._now = now

    def advance(self, **kwargs: float) -> datetime:
        self._now = self._now + timedelta(**kwargs)
        return self._now


class EventCollector:
    """In-memory ``EventSink`` used across service/domain tests."""

    def __init__(self) -> None:
        self.events: list[Any] = []

    async def publish(self, event: Any) -> None:
        self.events.append(event)


@pytest.fixture
def fixed_now() -> datetime:
    return FIXED_NOW


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def event_collector() -> EventCollector:
    return EventCollector()


@pytest.fixture
def task_repo():
    from tidal.adapters.memory import MemoryTaskRepo

    return MemoryTaskRepo()


@pytest.fixture
def queue_repo(clock: FakeClock):
    from tidal.adapters.memory import MemoryQueueRepo

    return MemoryQueueRepo(clock=clock.now)


@pytest.fixture
def tenant_repo():
    from tidal.adapters.memory import MemoryTenantRepo

    return MemoryTenantRepo()


@pytest.fixture
def audit_repo():
    from tidal.adapters.memory import MemoryAuditRepo

    return MemoryAuditRepo()


@pytest.fixture
def usage_repo():
    from tidal.adapters.memory import MemoryUsageRepo

    return MemoryUsageRepo()


@pytest.fixture
def checkpoint_store(tmp_path):
    from tidal.adapters.s3 import LocalCheckpointStore

    return LocalCheckpointStore(tmp_path / "checkpoints")


def make_task(**overrides: Any):
    from tidal.models import Task, TaskType

    data: dict[str, Any] = {
        "id": "a" * 32,
        "tenant_id": "tenant-1",
        "owner_uid": "u-1",
        "task_type": TaskType.CODE_DEV,
        "title": "Test task",
        "params": {"prompt": "hi"},
        "priority": 50,
        "created_at": FIXED_NOW,
        "updated_at": FIXED_NOW,
    }
    data.update(overrides)
    return Task(**data)


def make_tenant(**overrides: Any):
    from tidal.models import Tenant, TenantQuota

    data: dict[str, Any] = {
        "id": "tenant-1",
        "owner_uid": "u-1",
        "display_name": "Tenant One",
        "kind": "employee",
        "namespace": "tidal-u-u-1",
        "quota": TenantQuota(),
        "created_at": FIXED_NOW,
    }
    data.update(overrides)
    return Tenant(**data)


def make_entry(**overrides: Any):
    from tidal.models import QueueEntry

    data: dict[str, Any] = {
        "task_id": "a" * 32,
        "tenant_id": "tenant-1",
        "priority": 50,
        "deadline": None,
        "enqueue_seq": 1000,
        "queued_at": FIXED_NOW,
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
    }
    data.update(overrides)
    return QueueEntry(**data)


def make_audit_entry(**overrides: Any):
    from tidal.models import AuditEntry

    data: dict[str, Any] = {
        "entry_id": "e-1",
        "tenant_id": "tenant-1",
        "actor": "u-1",
        "action": "task.submit",
        "target": "a" * 32,
        "payload": {"k": "v"},
        "ts": FIXED_NOW,
        "prev_hash": "",
        "hash": "",
    }
    data.update(overrides)
    return AuditEntry(**data)


def day(iso: str) -> date:
    return date.fromisoformat(iso)