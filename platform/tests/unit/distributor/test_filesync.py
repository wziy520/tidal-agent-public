"""T8: tenant-prefixed file sync with traversal protection."""

from __future__ import annotations

import pytest

from services.distributor.filesync import FileSyncExecutor, MemoryFileStore
from tidal.distribution import DistributionTarget
from tidal.errors import ValidationError


@pytest.mark.asyncio
async def test_file_sync_writes_under_tenant_prefix(stack):
    task = await stack.add_task()
    stack.results.blobs[task.result_uri] = b"final-result"
    target = DistributionTarget(kind="file_sync", path_prefix="reports/2026")
    executor = FileSyncExecutor(stack.files, stack.results)
    uri = await executor.execute(task=task, target=target)
    assert uri.startswith("memory://tenants/tenant-1/users/u-1/reports/2026/")
    assert stack.files.files[uri.removeprefix("memory://")] == b"final-result"


@pytest.mark.asyncio
async def test_file_sync_prefers_edited_adoption_artifact(stack):
    task = await stack.add_task()
    stack.results.blobs[task.result_uri] = b"original-result"
    edited = "diff --git a/x b/x\n+reviewed\n"
    edited_task = task.model_copy(
        update={"params": {**task.params, "edited_artifact": edited}}
    )
    target = DistributionTarget(kind="file_sync", path_prefix="reports")
    executor = FileSyncExecutor(stack.files, stack.results)
    uri = await executor.execute(task=edited_task, target=target)
    assert stack.files.files[uri.removeprefix("memory://")] == edited.encode()


@pytest.mark.asyncio
async def test_file_sync_requires_result_uri(stack):
    task = await stack.add_task(result_uri=None)
    target = DistributionTarget(kind="file_sync", path_prefix="reports")
    executor = FileSyncExecutor(stack.files, stack.results)
    with pytest.raises(ValidationError):
        await executor.execute(task=task, target=target)


@pytest.mark.asyncio
async def test_file_store_rejects_traversal_and_bad_tenants():
    store = MemoryFileStore()
    with pytest.raises(ValidationError):
        await store.put(
            tenant_id="tenant-1", owner_uid="u-1", path="../escape", blob=b"x"
        )
    with pytest.raises(ValidationError):
        await store.put(
            tenant_id="tenant-1", owner_uid="../u", path="reports", blob=b"x"
        )
    with pytest.raises(ValidationError):
        await store.put(
            tenant_id="bad tenant", owner_uid="u-1", path="reports", blob=b"x"
        )
    with pytest.raises(ValidationError):
        await store.put(
            tenant_id="tenant-1", owner_uid="u-1", path="reports", blob=b"x" * (9 * 1024 * 1024)
        )


@pytest.mark.asyncio
async def test_file_store_isolates_tenants():
    store = MemoryFileStore()
    a = await store.put(tenant_id="tenant-a", owner_uid="u-1", path="r", blob=b"a")
    b = await store.put(tenant_id="tenant-b", owner_uid="u-1", path="r", blob=b"b")
    assert a != b
    assert store.files[a.removeprefix("memory://")] == b"a"
    assert store.files[b.removeprefix("memory://")] == b"b"