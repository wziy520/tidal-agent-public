"""W-06: watchdog cycle ordering, fail-closed behaviour and readiness."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from services.scheduler.adapters.memory import MemoryGateStateStore
from services.scheduler.window_state import WindowPhase, WindowState
from services.watchdog.emergency import EmergencyDetector
from services.watchdog.gate import GateController
from services.watchdog.loop import WatchdogLoop
from services.watchdog.prometheus import PromResult
from services.watchdog.signals import SIGNAL_SPECS, TRAINING_SPECS
from tests.conftest import FIXED_NOW
from tidal.config import TidalSettings
from tidal.headroom import Hysteresis

HEALTHY = {
    "ttft_p99_s": 0.3,
    "tpot_p99_s": 0.02,
    "error_ratio": 0.0,
    "queue_depth": 5.0,
    "kv_free_ratio": 0.8,
    "cpu_free_ratio": 0.8,
    "mem_free_ratio": 0.8,
    "psi_cpu": 0.01,
    "training_psi_cpu": 0.01,
    "training_dataloader_stall_s": 0.1,
    "training_throughput_degradation_ratio": 0.02,
    "agent_cpu_usage_ratio": 0.5,
    "llm_requests_per_s": 5.0,
}
TOTAL_SIGNALS = len(SIGNAL_SPECS) + len(TRAINING_SPECS)


class FakeClient:
    def __init__(
        self, values: dict[str, float] | None = None, *, stale: bool = False, mining: dict | None = None
    ) -> None:
        self.values = values or {}
        self.stale = stale
        self.mining = mining or {}
        self.last_durations: dict[str, float] = {}
        self.calls = 0

    async def instant_many(self, specs, *, now):
        self.calls += 1
        results = {}
        for name in specs:
            if self.stale:
                results[name] = PromResult(stale=True, error="down")
            elif name in self.mining:
                results[name] = PromResult(series=(float(self.mining[name]),), ts=now)
            else:
                value = self.values.get(name, HEALTHY.get(name, 0.5))
                results[name] = PromResult(series=(value,), ts=now)
            self.last_durations[name] = 0.01
        return results


class BoomClient:
    last_durations: dict[str, float] = {}

    async def instant_many(self, specs, *, now):
        raise RuntimeError("prometheus down")


class FakePublisher:
    def __init__(self) -> None:
        self.calls: list = []

    async def publish(self, decision, now, *, window_open):
        self.calls.append((decision, now, window_open))
        return True


class FakeMetrics:
    def __init__(self) -> None:
        self.query: list[tuple[str, float]] = []
        self.stale: list[str] = []
        self.headroom: list[float] = []
        self.phases: list[str] = []
        self.emergencies: list[str] = []
        self.gate_write_failures = 0
        self.cycles = 0
        self.errors = 0

    def observe_query(self, signal, seconds):
        self.query.append((signal, seconds))

    def signal_stale(self, signal):
        self.stale.append(signal)

    def set_headroom(self, value):
        self.headroom.append(value)

    def set_phase(self, phase):
        self.phases.append(getattr(phase, "value", phase))

    def emergency(self, reason):
        self.emergencies.append(reason)

    def gate_write_failure(self):
        self.gate_write_failures += 1

    def observe_cycle(self, seconds):
        self.cycles += 1

    def cycle_error(self):
        self.errors += 1


class FailingStore(MemoryGateStateStore):
    async def write(self, *args, **kwargs):
        raise RuntimeError("redis down")


def window_state(open_: bool = True, phase: WindowPhase = WindowPhase.OPEN) -> WindowState:
    return WindowState(
        phase=phase,
        open=open_,
        next_transition_at=None,
        drain_at=None,
        ts=FIXED_NOW,
    )


def build_loop(
    client,
    *,
    store=None,
    publisher=None,
    metrics=None,
    gate=None,
    start_streak=3,
    detector_streak=2,
):
    settings = TidalSettings()
    gate = gate or GateController(
        settings,
        hysteresis=Hysteresis(
            theta_start=settings.theta_start,
            theta_stop=settings.theta_stop,
            stop_streak=settings.stop_streak,
            start_streak=start_streak,
        ),
    )
    detector = EmergencyDetector(
        settings,
        emergency_streak=detector_streak,
        nonce_factory=lambda: "n-1",
    )
    return WatchdogLoop(
        settings,
        client,
        store or MemoryGateStateStore(),
        gate,
        detector,
        publisher or FakePublisher(),
        metrics=metrics or FakeMetrics(),
    )


async def test_healthy_cycle__composes_writes_and_opens_after_streak() -> None:
    store = MemoryGateStateStore()
    await store.write_window_state(window_state())
    metrics = FakeMetrics()
    loop = build_loop(FakeClient(), store=store, metrics=metrics)
    snapshots = [
        await loop.run_once(FIXED_NOW + timedelta(seconds=30 * i)) for i in range(3)
    ]
    assert snapshots[-1].admittable is True
    assert snapshots[-1].window_open is True
    gate = await store.read()
    assert gate is not None and gate.phase is WindowPhase.OPEN
    assert loop.ready(FIXED_NOW + timedelta(seconds=60)) is True
    assert len(metrics.query) > 0


async def test_prometheus_down__fail_closed_and_not_ready() -> None:
    store = MemoryGateStateStore()
    await store.write_window_state(window_state())
    metrics = FakeMetrics()
    loop = build_loop(FakeClient(stale=True), store=store, metrics=metrics)
    snapshot = await loop.run_once(FIXED_NOW)
    assert snapshot.headroom == 0.0
    assert snapshot.admittable is False
    gate = await store.read()
    assert gate is not None
    assert len(gate.stale_signals) == TOTAL_SIGNALS
    assert loop.ready(FIXED_NOW) is False
    assert len(metrics.stale) == TOTAL_SIGNALS


async def test_query_exception__no_raise_fail_closed() -> None:
    loop = build_loop(BoomClient())
    snapshot = await loop.run_once(FIXED_NOW)
    assert snapshot.headroom == 0.0


async def test_training_pool__degraded_psi__constrains_overall_headroom() -> None:
    store = MemoryGateStateStore()
    await store.write_window_state(window_state())
    gate = GateController(TidalSettings())
    loop = build_loop(
        FakeClient(values={"training_psi_cpu": 0.09}),
        store=store,
        gate=gate,
    )
    snapshots = [
        await loop.run_once(FIXED_NOW + timedelta(seconds=30 * i)) for i in range(3)
    ]
    assert snapshots[-1].headroom == pytest.approx(0.1)
    assert snapshots[-1].admittable is False
    assert gate.pool_headroom["training"] == pytest.approx(0.1)
    assert gate.pool_headroom["default"] > 0.5


async def test_window_state_missing__window_closed() -> None:
    loop = build_loop(FakeClient())
    snapshot = await loop.run_once(FIXED_NOW)
    assert snapshot.window_open is False


async def test_emergency__forces_pause_and_publishes() -> None:
    store = MemoryGateStateStore()
    await store.write_window_state(window_state())
    publisher = FakePublisher()
    metrics = FakeMetrics()
    gate = GateController(TidalSettings())
    loop = build_loop(
        FakeClient(values={"ttft_p99_s": 11.0}),
        store=store,
        publisher=publisher,
        metrics=metrics,
        gate=gate,
    )
    await loop.run_once(FIXED_NOW)
    snapshot = await loop.run_once(FIXED_NOW + timedelta(seconds=30))
    assert len(publisher.calls) == 1
    assert publisher.calls[0][0].triggered is True
    assert gate.emergency_hold is True
    assert snapshot.admittable is False
    assert metrics.emergencies == ["ttft_redline"]


async def test_mining_signal__publishes_without_emergency() -> None:
    publisher = FakePublisher()
    loop = build_loop(
        FakeClient(mining={"agent_cpu_usage_ratio": 0.97, "llm_requests_per_s": 0.0}),
        publisher=publisher,
    )
    await loop.run_once(FIXED_NOW)
    assert len(publisher.calls) == 1
    assert publisher.calls[0][0].mining is True
    assert publisher.calls[0][0].triggered is False


async def test_gate_write_failure__cycle_continues() -> None:
    metrics = FakeMetrics()
    loop = build_loop(FakeClient(), store=FailingStore(), metrics=metrics)
    snapshot = await loop.run_once(FIXED_NOW)
    assert snapshot.headroom > 0
    assert metrics.gate_write_failures == 1


def test_next_delay__drift_compensation() -> None:
    loop = build_loop(FakeClient())
    assert loop.next_delay(10.0) == 20.0
    assert loop.next_delay(31.0) == 0.0


async def test_run_forever__already_stopped() -> None:
    loop = build_loop(FakeClient())
    stop = asyncio.Event()
    stop.set()
    await loop.run_forever(stop)


async def test_run_forever__sleeps_with_drift_compensation() -> None:
    loop = build_loop(FakeClient())
    stop = asyncio.Event()
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)
        stop.set()

    loop._sleep = sleep  # type: ignore[attr-defined]
    await loop.run_forever(stop)
    assert delays and delays[0] >= 0.0


async def test_ready__window_expires() -> None:
    loop = build_loop(FakeClient())
    assert loop.ready(FIXED_NOW) is False
    await loop.run_once(FIXED_NOW)
    assert loop.ready(FIXED_NOW + timedelta(seconds=60)) is True
    assert loop.ready(FIXED_NOW + timedelta(seconds=91)) is False

async def test_properties__last_success_and_prom_ok() -> None:
    loop = build_loop(FakeClient())
    assert loop.last_success is None
    assert loop.last_prometheus_ok_at is None
    await loop.run_once(FIXED_NOW)
    assert loop.last_success == FIXED_NOW
    assert loop.last_prometheus_ok_at == FIXED_NOW


class BrokenWindowStore(MemoryGateStateStore):
    async def read_window_state(self):
        raise RuntimeError("redis down")


async def test_window_read_failure__treated_as_missing() -> None:
    loop = build_loop(FakeClient(), store=BrokenWindowStore())
    snapshot = await loop.run_once(FIXED_NOW)
    assert snapshot.window_open is False


async def test_mining_specs_empty__no_aux_query() -> None:
    loop = WatchdogLoop(
        TidalSettings(),
        FakeClient(),
        MemoryGateStateStore(),
        GateController(TidalSettings()),
        EmergencyDetector(TidalSettings()),
        FakePublisher(),
        metrics=FakeMetrics(),
        mining_specs=(),
    )
    await loop.run_once(FIXED_NOW)
    assert loop.last_success == FIXED_NOW


async def test_now__sync_async_default() -> None:
    loop = build_loop(FakeClient())

    class SyncClock:
        def now(self):
            return FIXED_NOW

    class AsyncClock:
        async def now(self):
            return FIXED_NOW

    loop._clock = SyncClock()  # type: ignore[attr-defined]
    assert await loop._now() == FIXED_NOW  # type: ignore[attr-defined]
    loop._clock = AsyncClock()  # type: ignore[attr-defined]
    assert await loop._now() == FIXED_NOW  # type: ignore[attr-defined]
    loop._clock = None  # type: ignore[attr-defined]
    assert (await loop._now()).tzinfo is not None  # type: ignore[attr-defined]


async def test_wait__zero_and_timeout() -> None:
    loop = build_loop(FakeClient())
    stop = asyncio.Event()
    await loop._wait(stop, 0.0)  # type: ignore[attr-defined]
    await loop._wait(stop, 0.01)  # type: ignore[attr-defined]


async def test_run_forever__cycle_error_isolated() -> None:
    loop = build_loop(FakeClient())
    metrics = loop._metrics  # type: ignore[attr-defined]
    stop = asyncio.Event()

    async def boom(now):
        raise RuntimeError("cycle failed")

    loop.run_once = boom  # type: ignore[method-assign]

    async def sleep(seconds: float) -> None:
        stop.set()

    loop._sleep = sleep  # type: ignore[attr-defined]
    await loop.run_forever(stop)
    assert metrics.errors == 1
