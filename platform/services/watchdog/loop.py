"""Watchdog 30s cycle: query -> compose -> publish -> emergency (W-06)."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from services.scheduler.ports import GateStateStore
from services.scheduler.window_state import WindowPhase, WindowState
from services.watchdog.emergency import EmergencyDetector
from services.watchdog.gate import GateController
from services.watchdog.publish import EmergencyPublisher
from services.watchdog.signals import (
    MINING_SPECS,
    SIGNAL_SPECS,
    TRAINING_SPECS,
    SignalBundle,
    SignalSpec,
    assemble_signals,
    reduce_series,
)
from tidal.config import TidalSettings
from tidal.headroom import compute_headroom
from tidal.models import HeadroomSnapshot

logger = logging.getLogger(__name__)


class WatchdogLoop:
    def __init__(
        self,
        settings: TidalSettings,
        client: object,
        gate_store: GateStateStore,
        gate_controller: GateController,
        detector: EmergencyDetector,
        emergency_publisher: EmergencyPublisher,
        *,
        clock: object | None = None,
        metrics: object | None = None,
        specs: tuple[SignalSpec, ...] = SIGNAL_SPECS,
        training_specs: tuple[SignalSpec, ...] = TRAINING_SPECS,
        mining_specs: tuple[SignalSpec, ...] = MINING_SPECS,
        tp8_specs: tuple[SignalSpec, ...] = (),
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] | None = None,
    ) -> None:
        self._settings = settings
        self._client = client
        self._gate_store = gate_store
        self._gate = gate_controller
        self._detector = detector
        self._publisher = emergency_publisher
        self._clock = clock
        self._metrics = metrics
        self._specs = specs
        self._training_specs = training_specs
        self._mining_specs = mining_specs
        self._tp8_specs = tp8_specs
        self._monotonic = monotonic
        self._sleep = sleep
        self._last_success: datetime | None = None
        self._last_prometheus_ok_at: datetime | None = None

    @property
    def last_success(self) -> datetime | None:
        return self._last_success

    @property
    def last_prometheus_ok_at(self) -> datetime | None:
        return self._last_prometheus_ok_at

    async def run_once(self, now: datetime) -> HeadroomSnapshot:
        window = await self._read_window()
        all_specs = self._specs + self._training_specs
        results = await self._query(all_specs, now)
        bundle = assemble_signals(
            results,
            now,
            specs=self._specs,
            stale_after_s=self._settings.stale_after_s,
        )
        training_bundle = (
            assemble_signals(
                results,
                now,
                specs=self._training_specs,
                stale_after_s=self._settings.stale_after_s,
            )
            if self._training_specs
            else None
        )
        self._record_query_metrics(results, bundle)
        if training_bundle is not None:
            self._record_training_metrics(results, training_bundle)
        tp8_headroom = await self._tp8_pool_headroom(now)
        snapshot = self._gate.evaluate(
            bundle,
            window,
            now,
            training_bundle=training_bundle,
            tp8_headroom=tp8_headroom,
        )
        phase = window.phase if window is not None else WindowPhase.CLOSED
        stale_signals = bundle.stale_signals + (
            training_bundle.stale_signals if training_bundle is not None else ()
        )
        for pool, value in self._gate.pool_headroom.items():
            self._notify("set_pool_headroom", pool, value)
        mining_values = await self._mining_values(now)
        window_open = window.open if window is not None else False
        decision = self._detector.evaluate(
            bundle,
            now,
            snapshot.headroom,
            window_open,
            mining_values=mining_values,
        )
        if decision.triggered:
            self._gate.force_pause(decision.reason)
            # The snapshot was composed before the hold; publish the hold too.
            snapshot = snapshot.model_copy(update={"admittable": False})
            self._notify("emergency", decision.reason)
        elif self._gate.emergency_hold and not self._detector.hold_active(now):
            # P1-3: the hold window elapsed (or an operator cleared it); release
            # the emergency hold so admittable can recover.
            self._gate.clear_emergency_hold()
            self._detector.clear_hold()
            self._notify("emergency_cleared")
        # P3-2: persist the emergency flag together with the snapshot so the
        # scheduler/console see both the hold and the admission decision.
        await self._write_gate(snapshot, phase, stale_signals)
        if decision.triggered or decision.mining:
            await self._publisher.publish(decision, now, window_open=window_open)
        self._notify("set_headroom", snapshot.headroom)
        self._notify("set_phase", phase)
        if any(
            not result.stale and result.error is None for result in results.values()
        ):
            self._last_prometheus_ok_at = now
        self._last_success = now
        return snapshot

    async def run_forever(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            started = self._monotonic()
            try:
                await self.run_once(await self._now())
                self._notify("observe_cycle", self._monotonic() - started)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("watchdog cycle failed")
                self._notify("cycle_error")
            delay = self.next_delay(self._monotonic() - started)
            await self._wait(stop_event, delay)

    def ready(self, now: datetime) -> bool:
        if self._last_prometheus_ok_at is None:
            return False
        age = (now - self._last_prometheus_ok_at).total_seconds()
        return age <= self._settings.stale_after_s

    def next_delay(self, elapsed: float) -> float:
        return max(0.0, float(self._settings.watchdog_interval_s) - elapsed)

    async def _read_window(self) -> WindowState | None:
        try:
            return await self._gate_store.read_window_state()
        except Exception:
            logger.warning("window state read failed", exc_info=True)
            return None

    async def _query(
        self, specs: tuple[SignalSpec, ...], now: datetime
    ) -> dict[str, Any]:
        try:
            return await self._client.instant_many(  # type: ignore[attr-defined]
                {spec.name: spec.query for spec in specs}, now=now
            )
        except Exception:
            logger.warning("prometheus batch query failed", exc_info=True)
            return {}

    def _record_query_metrics(
        self, results: dict[str, Any], bundle: SignalBundle
    ) -> None:
        durations = getattr(self._client, "last_durations", {}) or {}
        for spec in self._specs:
            self._notify("observe_query", spec.name, float(durations.get(spec.name, 0.0)))
            if spec.name in bundle.stale_signals:
                self._notify("signal_stale", spec.name)

    def _record_training_metrics(
        self, results: dict[str, Any], bundle: SignalBundle
    ) -> None:
        durations = getattr(self._client, "last_durations", {}) or {}
        for spec in self._training_specs:
            self._notify("observe_query", spec.name, float(durations.get(spec.name, 0.0)))
            if spec.name in bundle.stale_signals:
                self._notify("signal_stale", spec.name)

    async def _write_gate(
        self,
        snapshot: HeadroomSnapshot,
        phase: WindowPhase,
        stale_signals: tuple[str, ...],
    ) -> None:
        try:
            await self._gate_store.write(
                snapshot,
                phase,
                stale_signals=stale_signals,
                emergency=self._gate.emergency_hold,
            )
        except Exception:
            logger.warning("gate state write failed", exc_info=True)
            self._notify("gate_write_failure")

    async def _mining_values(self, now: datetime) -> dict[str, float]:
        if not self._mining_specs:
            return {}
        results = await self._query(self._mining_specs, now)
        values: dict[str, float] = {}
        for spec in self._mining_specs:
            result = results.get(spec.name)
            if result is None or result.stale or result.error is not None:
                # P3-6: a missing LLM signal must be non-finite so
                # ``detect_mining`` fails closed instead of treating "no data"
                # as "zero LLM calls" and raising a false mining alert.
                values[spec.name] = float("nan")
                continue
            reduced = reduce_series(result.series, spec.reducer)
            values[spec.name] = float("nan") if reduced is None else reduced
        return values

    async def _tp8_pool_headroom(self, now: datetime) -> float | None:
        """P3-1: compose an independent TP8 pool headroom when configured."""

        if not self._tp8_specs:
            return None
        results = await self._query(self._tp8_specs, now)
        bundle = assemble_signals(
            results,
            now,
            specs=self._tp8_specs,
            stale_after_s=self._settings.stale_after_s,
        )
        redlines = {spec.name: spec.redline for spec in self._tp8_specs}
        directions = {spec.name: spec.direction for spec in self._tp8_specs}
        headroom = compute_headroom(
            bundle.values,
            redlines,
            directions=directions,
            required=tuple(redlines),
        )
        return headroom.headroom

    async def _now(self) -> datetime:
        if self._clock is None:
            return datetime.now(UTC)
        value = self._clock.now()  # type: ignore[attr-defined]
        if inspect.isawaitable(value):
            value = await value
        return value

    async def _wait(self, stop_event: asyncio.Event, delay: float) -> None:
        if self._sleep is not None:
            await self._sleep(delay)
            return
        if delay <= 0:
            return
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=delay)
        except TimeoutError:
            return

    def _notify(self, name: str, *args: object) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder(*args)