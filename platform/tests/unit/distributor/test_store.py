"""Distribution record store semantics (upsert + stale-write guard)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from services.distributor.store import MemoryDistributionStore
from tidal.distribution import DistributionRecord, DistributionTarget
from tidal.errors import Conflict

from .conftest import NOW


def record(**overrides) -> DistributionRecord:
    data = {
        "id": "d" * 32,
        "task_id": "t" * 32,
        "owner_uid": "u-1",
        "target": DistributionTarget(kind="console"),
        "created_at": NOW,
        "updated_at": NOW,
    }
    data.update(overrides)
    return DistributionRecord(**data)


@pytest.mark.asyncio
async def test_save_get_and_list_by_task():
    store = MemoryDistributionStore()
    first = record()
    second = record(id="e" * 32)
    await store.save(first)
    await store.save(second)
    assert await store.get(first.id) == first
    listed = await store.list_by_task(first.task_id)
    assert {item.id for item in listed} == {first.id, second.id}
    assert await store.list_by_task("missing") == []


@pytest.mark.asyncio
async def test_save_rejects_stale_updates():
    store = MemoryDistributionStore()
    newer = record(updated_at=NOW + timedelta(seconds=1))
    await store.save(newer)
    with pytest.raises(Conflict):
        await store.save(record(updated_at=NOW))
    assert await store.get(newer.id) == newer