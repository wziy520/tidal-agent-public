"""W-04: gate state and emergency event publishing with nonce dedupe."""

from __future__ import annotations

from datetime import timedelta

import fakeredis.aioredis
import pytest

from services.scheduler.adapters.memory import MemoryGateStateStore
from services.scheduler.window_state import WindowPhase
from services.watchdog.emergency import EmergencyDecision
from services.watchdog.publish import (
    EmergencyPublisher,
    GatePublisher,
    MemoryNonceStore,
    RedisNonceStore,
)
from tests.conftest import FIXED_NOW
from tidal.models import HeadroomSnapshot


def snapshot() -> HeadroomSnapshot:
    return HeadroomSnapshot(
        ts=FIXED_NOW, margins={"ttft_p99_s": 0.4}, headroom=0.4, window_open=True
    )


class FakeSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def publish_json(self, event: dict) -> None:
        self.events.append(event)


class FailingSink:
    async def publish_json(self, event: dict) -> None:
        raise RuntimeError("stream down")


class Metrics:
    def __init__(self) -> None:
        self.write_failures = 0
        self.publish_failures = 0

    def gate_write_failure(self) -> None:
        self.write_failures += 1

    def emergency_publish_failure(self) -> None:
        self.publish_failures += 1


async def test_gate_publisher__writes_snapshot_and_phase() -> None:
    store = MemoryGateStateStore()
    publisher = GatePublisher(store)
    assert await publisher.publish(snapshot(), WindowPhase.OPEN, stale_signals=("psi_cpu",)) is True
    gate = await store.read()
    assert gate is not None
    assert gate.phase is WindowPhase.OPEN
    assert gate.stale_signals == ("psi_cpu",)


async def test_gate_publisher__write_failure__false_and_metric() -> None:
    class FailingStore:
        async def write(self, *args, **kwargs):
            raise RuntimeError("redis down")

    metrics = Metrics()
    publisher = GatePublisher(FailingStore(), metrics=metrics)
    assert await publisher.publish(snapshot(), WindowPhase.OPEN) is False
    assert metrics.write_failures == 1


async def test_emergency_publisher__publishes_once_by_nonce() -> None:
    sink = FakeSink()
    publisher = EmergencyPublisher(sink, MemoryNonceStore())
    decision = EmergencyDecision(
        triggered=True,
        reason="ttft_redline",
        need_slots=7,
        nonce="n-1",
        suppress_alert=True,
    )
    assert await publisher.publish(decision, FIXED_NOW, window_open=True) is True
    assert await publisher.publish(decision, FIXED_NOW, window_open=True) is False
    assert len(sink.events) == 1
    event = sink.events[0]
    assert event["type"] == "emergency_preemption"
    assert event["reason"] == "ttft_redline"
    assert event["need_slots"] == 7
    assert event["nonce"] == "n-1"
    assert event["suppress_alert"] is True
    assert event["ts"] == FIXED_NOW.isoformat()


async def test_emergency_publisher__mining_payload() -> None:
    sink = FakeSink()
    publisher = EmergencyPublisher(sink, MemoryNonceStore())
    decision = EmergencyDecision(
        triggered=False, reason="mining_suspect", need_slots=0, nonce="m-1", mining=True
    )
    assert await publisher.publish(decision, FIXED_NOW, window_open=False) is True
    assert sink.events[0]["type"] == "mining_suspect"


async def test_emergency_publisher__nothing_to_do__false() -> None:
    publisher = EmergencyPublisher(FakeSink(), MemoryNonceStore())
    decision = EmergencyDecision(triggered=False, reason="none", need_slots=0, nonce="x")
    assert await publisher.publish(decision, FIXED_NOW, window_open=True) is False


async def test_emergency_publisher__sink_failure__false_and_metric() -> None:
    metrics = Metrics()
    publisher = EmergencyPublisher(FailingSink(), MemoryNonceStore(), metrics=metrics)
    decision = EmergencyDecision(
        triggered=True, reason="ttft_redline", need_slots=3, nonce="n-2"
    )
    assert await publisher.publish(decision, FIXED_NOW, window_open=True) is False
    assert metrics.publish_failures == 1


async def test_memory_nonce_store__claim_once() -> None:
    store = MemoryNonceStore()
    assert await store.claim("a", ttl_s=60) is True
    assert await store.claim("a", ttl_s=60) is False
    assert await store.claim("b", ttl_s=60) is True


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


async def test_redis_nonce_store__setnx(redis) -> None:
    store = RedisNonceStore(redis)
    assert await store.claim("n-1", ttl_s=600) is True
    assert await store.claim("n-1", ttl_s=600) is False


async def test_emergency_payload_ts_is_aware() -> None:
    sink = FakeSink()
    decision = EmergencyDecision(
        triggered=True, reason="r", need_slots=1, nonce="n", suppress_alert=False
    )
    await EmergencyPublisher(sink, MemoryNonceStore()).publish(
        decision, FIXED_NOW + timedelta(seconds=5), window_open=False
    )
    assert sink.events[0]["ts"] == (FIXED_NOW + timedelta(seconds=5)).isoformat()

async def test_redis_json_sink__xadd_roundtrip(redis) -> None:
    import json

    from services.watchdog.publish import RedisJsonEventSink

    sink = RedisJsonEventSink(redis, "tidal:sched:events")
    await sink.publish_json({"type": "mining_suspect", "nonce": "m"})
    entries = await redis.xrange("tidal:sched:events")
    assert entries
    assert json.loads(entries[0][1]["data"])["nonce"] == "m"
