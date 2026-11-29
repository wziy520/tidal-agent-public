"""E7a: distribution isolation - owner binding, cross-prefix rejection, audit."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from services.distributor.filesync import FileSyncExecutor, MemoryFileStore
from tidal.distribution import DistributionTarget
from tidal.errors import ValidationError
from tidal.models import Task, TaskType
from tidal.statemachine import TaskState

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


class Results:
    async def get(self, uri: str) -> bytes:
        return b"payload"


def make_task(**overrides) -> Task:
    data = {
        "id": "t" * 32,
        "tenant_id": "tenant-a",
        "owner_uid": "owner-a",
        "task_type": TaskType.CODE_DEV,
        "title": "task",
        "params": {},
        "created_at": NOW,
        "updated_at": NOW,
        "state": TaskState.SUCCEEDED,
        "result_uri": "s3://results/1",
    }
    data.update(overrides)
    return Task(**data)


@pytest.mark.parametrize(
    "prefix",
    ["tenants/tenant-b/exports", "tenants/tenant-b", "users/owner-b/exports"],
)
async def test_file_sync__cross_tenant_or_owner_prefix_rejected(prefix: str) -> None:
    executor = FileSyncExecutor(MemoryFileStore(), Results())
    target = DistributionTarget(kind="file_sync", path_prefix=prefix)
    with pytest.raises(ValidationError):
        await executor.execute(task=make_task(), target=target)


@pytest.mark.parametrize(
    "prefix",
    ["exports", "tenants/tenant-a/exports", "users/owner-a/reports"],
)
async def test_file_sync__own_tenant_prefix_allowed(prefix: str) -> None:
    executor = FileSyncExecutor(MemoryFileStore(), Results())
    target = DistributionTarget(kind="file_sync", path_prefix=prefix)
    uri = await executor.execute(task=make_task(), target=target)
    assert "tenants/tenant-a/users/owner-a/" in uri


async def test_file_sync__store_key_is_always_tenant_scoped() -> None:
    store = MemoryFileStore()
    executor = FileSyncExecutor(store, Results())
    target = DistributionTarget(kind="file_sync", path_prefix="exports")
    await executor.execute(task=make_task(), target=target)
    assert list(store.files) == ["tenants/tenant-a/users/owner-a/exports/" + "t" * 32 + ".bin"]


def test_isolation_entry__owner_bind_failure_is_blocked() -> None:
    from services.apiserver.routers.distributions import isolation_entry

    entry = isolation_entry(
        {
            "distribution_id": "dist-1",
            "owner_uid": "owner-a",
            "credential_id": "cred-1",
            "host": "git.example.com",
            "scope": {"repo": "org/repo"},
            "owner_bind_verified": False,
            "state": "failed",
        },
        ts=NOW,
        action="distribution.failed",
    )
    assert entry["id"] == "dist-1"
    assert entry["owner_uid"] == "owner-a"
    assert entry["credential_id"] == "cred-1"
    assert entry["host"] == "git.example.com"
    assert entry["scope"] == '{"repo":"org/repo"}'
    assert entry["owner_bind_verified"] is False
    assert entry["result"] == "blocked"
    assert entry["ts"] == NOW.isoformat()


def test_isolation_entry__verified_delivery() -> None:
    from services.apiserver.routers.distributions import isolation_entry

    entry = isolation_entry(
        {"owner_uid": "owner-a", "owner_bind_verified": True, "state": "delivered"},
        ts=NOW,
        action="distribution.delivered",
    )
    assert entry["owner_bind_verified"] is True
    assert entry["result"] == "delivered"


def test_isolation_entry__cross_prefix_rejection_is_blocked() -> None:
    from services.apiserver.routers.distributions import isolation_entry

    entry = isolation_entry(
        {
            "owner_uid": "owner-a",
            "owner_bind_verified": True,
            "state": "failed",
            "reason": "cross-tenant file prefix is not allowed",
        },
        ts=NOW,
        action="distribution.failed",
    )
    assert entry["result"] == "blocked"