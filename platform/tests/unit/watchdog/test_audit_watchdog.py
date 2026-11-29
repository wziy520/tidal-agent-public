"""Regression tests for watchdog audit fixes (P1-3/P3-1/P3-2/P3-5/P3-6)."""

from __future__ import annotations

from datetime import timedelta

from services.scheduler.adapters.memory import MemoryGateStateStore
from services.watchdog.emergency import EmergencyDetector, detect_mining
from services.watchdog.gate import GateController
from services.watchdog.loop import WatchdogLoop
from services.watchdog.prometheus import PromResult
from services.watchdog.publish import EmergencyPublisher, MemoryNonceStore
from services.watchdog.signals import MINING_SPECS, SignalSpec
from tests.conftest import FIXED_NOW
from tests.unit.watchdog.test_loop import (
    FakeClient,
    FakeMetrics,
    FakePublisher,
    window_state,
)
from tidal.config import TidalSettings


class MiningStaleClient(FakeClient):
    async def instant_many(self, specs, *, now):
        results = await super().instant_many(specs, now=now)
        mining_names = {spec.name for spec in MINING_SPECS}
        for name in list(results):
            if name in mining_names:
                results[name] = PromResult(stale=True, error="metrics_down")
        return results


async def test_emergency_hold_is_cleared_after_hold_window() -> None:
    """P1-3: a triggered emergency hold must not be permanent."""

    settings = TidalSettings()
    gate = GateController(settings)
    detector = EmergencyDetector(
        settings,
        emergency_streak=1,
        cooldown_s=0,
        hold_s=10,
        nonce_factory=lambda: "n-1",
    )
    store = MemoryGateStateStore()
    await store.write_window_state(window_state())
    loop = WatchdogLoop(
        settings,
        FakeClient(values={"ttft_p99_s": 20.0}),
        store,
        gate,
        detector,
        FakePublisher(),
        metrics=FakeMetrics(),
    )
    await loop.run_once(FIXED_NOW)
    assert gate.emergency_hold is True
    held = await store.read()
    assert held is not None and held.emergency is True  # P3-2

    # Healthy signals after the hold window: no re-trigger, so the hold clears.
    loop._client = FakeClient()
    await loop.run_once(FIXED_NOW + timedelta(seconds=11))
    assert gate.emergency_hold is False
    released = await store.read()
    assert released is not None and released.emergency is False


async def test_stale_mining_signals_do_not_raise_false_mining_alert() -> None:
    """P3-6: missing LLM metrics are non-finite, never "zero requests"."""

    settings = TidalSettings()
    detector = EmergencyDetector(settings)
    loop = WatchdogLoop(
        settings,
        MiningStaleClient(values={"agent_cpu_usage_ratio": 0.99}),
        MemoryGateStateStore(),
        GateController(settings),
        detector,
        FakePublisher(),
        metrics=FakeMetrics(),
    )
    values = await loop._mining_values(FIXED_NOW)
    assert all(value != value for value in values.values())  # NaN
    assert detect_mining(0.99, values["llm_requests_per_s"]) is False


async def test_tp8_gate_uses_independent_pool_headroom() -> None:
    """P3-1: TP8 decisions can be driven by a TP8-specific pool signal."""

    settings = TidalSettings()
    tp8_spec = SignalSpec(
        "tp8_free_ratio",
        '1 - max(avg by (instance) (rate(node_cpu_seconds_total{mode!="idle",pool="tp8"}[5m])))',
        "max",
        "higher_better",
        0.50,
    )
    gate = GateController(settings, tp8_required=True)
    store = MemoryGateStateStore()
    await store.write_window_state(window_state())
    loop = WatchdogLoop(
        settings,
        FakeClient(values={"ttft_p99_s": 3.5, "tp8_free_ratio": 0.5}),
        store,
        gate,
        EmergencyDetector(settings),
        FakePublisher(),
        metrics=FakeMetrics(),
        tp8_specs=(tp8_spec,),
    )
    snapshot = None
    for _ in range(3):
        snapshot = await loop.run_once(FIXED_NOW)
    assert snapshot is not None
    assert snapshot.headroom < settings.tp8_theta_start  # aggregate is 0.30
    assert snapshot.admittable is True  # TP8 pool headroom is 1.0
    assert gate.tp8_headroom == 1.0


class FailingSink:
    async def publish_json(self, event):
        raise RuntimeError("redis down")


class RecordingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def publish_json(self, event):
        self.events.append(dict(event))


async def test_failed_emergency_publish_releases_nonce() -> None:
    """P3-5: a transient publish failure must not consume the nonce."""

    from services.watchdog.emergency import EmergencyDecision

    nonces = MemoryNonceStore()
    decision = EmergencyDecision(
        triggered=True, reason="ttft_redline", need_slots=2, nonce="n-1"
    )
    failing = EmergencyPublisher(FailingSink(), nonces)
    assert await failing.publish(decision, FIXED_NOW, window_open=False) is False

    sink = RecordingSink()
    retry = EmergencyPublisher(sink, nonces)
    assert await retry.publish(decision, FIXED_NOW, window_open=False) is True
    assert len(sink.events) == 1