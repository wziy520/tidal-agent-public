"""US-004/017: queue position/depth and tidal status snapshot service."""

from __future__ import annotations

import pytest

from services.scheduler.adapters.memory import (
    MemoryGateStateStore,
    MemorySchedulerQueue,
    MemorySnapshotStore,
)
from services.scheduler.eta import QueueSnapshot
from services.scheduler.status import QueueStatusService
from services.scheduler.window_state import WindowPhase, WindowState
from tests.conftest import FIXED_NOW, make_entry
from tidal.errors import ValidationError
from tidal.models import HeadroomSnapshot


def snapshot() -> QueueSnapshot:
    return QueueSnapshot(
        ts=FIXED_NOW,
        phase=WindowPhase.OPEN,
        window_open=True,
        headroom=0.4,
        global_depth=2,
        depths={"tenant-1": 2},
        running=3,
        capacity_slots=100,
        mean_service_s=1800.0,
    )


class FailingStore:
    async def set_json(self, key, payload, ttl_s=None):
        raise RuntimeError("redis down")

    async def get_json(self, key):
        raise RuntimeError("redis down")


async def service(gate_store=None, store=None):
    queue = MemorySchedulerQueue(clock=lambda: FIXED_NOW)
    await queue.enqueue(make_entry(task_id="a0", tenant_id="tenant-1"))
    await queue.enqueue(make_entry(task_id="b0", tenant_id="tenant-1"))
    return QueueStatusService(
        queue,
        store or MemorySnapshotStore(),
        gate_store=gate_store,
    )


async def test_position__queried_from_queue() -> None:
    svc = await service()
    assert await svc.position("a0") == {"task_id": "a0", "position": 1, "source": "pg"}
    assert (await svc.position("missing"))["position"] == 0


async def test_depth__returns_tenant_and_global() -> None:
    svc = await service()
    assert await svc.depth() == {"__global__": 2, "tenant-1": 2}


async def test_snapshot__publish_and_read_roundtrip() -> None:
    svc = await service()
    assert await svc.publish_snapshot(snapshot()) is True
    assert await svc.read_snapshot() == snapshot()


async def test_snapshot__publish_failure__false_and_metric() -> None:
    class Metrics:
        def __init__(self) -> None:
            self.failures = 0

        def snapshot_publish_failure(self) -> None:
            self.failures += 1

    metrics = Metrics()
    svc = QueueStatusService(
        MemorySchedulerQueue(clock=lambda: FIXED_NOW),
        FailingStore(),
        metrics=metrics,
    )
    assert await svc.publish_snapshot(snapshot()) is False
    assert metrics.failures == 1


async def test_read_snapshot__corrupt_payload__none() -> None:
    class Corrupt:
        async def set_json(self, key, payload, ttl_s=None):
            return None

        async def get_json(self, key):
            return {"bad": "payload"}

    svc = QueueStatusService(MemorySchedulerQueue(), Corrupt())
    assert await svc.read_snapshot() is None


async def test_tidal_status__cache_hit() -> None:
    svc = await service()
    await svc.publish_snapshot(snapshot())
    status = await svc.tidal_status(FIXED_NOW)
    assert status["source"] == "cache"
    assert status["global_depth"] == 2
    assert status["headroom"] == 0.4
    assert status["window"]["phase"] == "open"


async def test_tidal_status__cache_miss__falls_back_to_pg() -> None:
    gate_store = MemoryGateStateStore()
    await gate_store.write(
        HeadroomSnapshot(
            ts=FIXED_NOW, margins={}, headroom=0.2, window_open=True, admittable=True
        ),
        WindowPhase.PAUSED_BY_SLO,
    )
    await gate_store.write_window_state(
        WindowState(
            phase=WindowPhase.PAUSED_BY_SLO,
            open=True,
            next_transition_at=None,
            drain_at=None,
            ts=FIXED_NOW,
            headroom=0.2,
        )
    )
    svc = await service(gate_store=gate_store)
    status = await svc.tidal_status(FIXED_NOW)
    assert status["source"] == "pg"
    assert status["global_depth"] == 2
    assert status["headroom"] == 0.2
    assert status["window"]["phase"] == "paused_by_slo"


async def test_build_snapshot__captures_inputs() -> None:
    svc = await service()
    built = await svc.build_snapshot(
        FIXED_NOW,
        phase=WindowPhase.OPEN,
        window_open=True,
        headroom=0.5,
        running=4,
        capacity_slots=50,
    )
    assert isinstance(built, QueueSnapshot)
    assert built.global_depth == 2
    assert built.depths["tenant-1"] == 2
    assert built.running == 4
    assert built.mean_service_s == 1800.0


async def test_service_requires_valid_ttl() -> None:
    with pytest.raises(ValidationError):
        QueueStatusService(MemorySchedulerQueue(), MemorySnapshotStore(), snapshot_ttl_s=0)