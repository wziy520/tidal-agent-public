"""Prometheus metrics for the watchdog (Spec 01 §3.7)."""

from __future__ import annotations

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, generate_latest

KNOWN_PHASES = ("closed", "open", "paused_by_slo", "draining")


class WatchdogMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        registry = self.registry
        self.query_seconds = Histogram(
            "tidal_watchdog_query_seconds",
            "Prometheus query duration",
            ["signal"],
            registry=registry,
        )
        self.stale_total = Counter(
            "tidal_watchdog_signal_stale_total",
            "Stale or failed signal samples",
            ["signal"],
            registry=registry,
        )
        self.headroom = Gauge(
            "tidal_headroom", "Latest headroom (min margin)", registry=registry
        )
        self.pool_headroom = Gauge(
            "tidal_pool_headroom",
            "Per-pool headroom (independently min-composed)",
            ["pool"],
            registry=registry,
        )
        self.gate_phase = Gauge(
            "tidal_watchdog_gate_phase",
            "Current gate phase (1 for active)",
            ["phase"],
            registry=registry,
        )
        self.emergency_total = Counter(
            "tidal_emergency_total",
            "Emergency triggers by reason",
            ["reason"],
            registry=registry,
        )
        self.gate_write_failures = Counter(
            "tidal_watchdog_gate_write_failures_total",
            "gate_state write failures",
            registry=registry,
        )
        self.emergency_publish_failures = Counter(
            "tidal_watchdog_emergency_publish_failures_total",
            "Emergency event publish failures",
            registry=registry,
        )
        self.cycles = Counter(
            "tidal_watchdog_cycles_total", "Watchdog cycles", registry=registry
        )
        self.cycle_errors = Counter(
            "tidal_watchdog_cycle_errors_total",
            "Watchdog cycle errors",
            registry=registry,
        )
        for phase in KNOWN_PHASES:
            self.gate_phase.labels(phase=phase).set(0)

    def observe_query(self, signal: str, seconds: float) -> None:
        self.query_seconds.labels(signal=signal).observe(seconds)

    def signal_stale(self, signal: str, count: int = 1) -> None:
        self.stale_total.labels(signal=signal).inc(count)

    def set_headroom(self, value: float) -> None:
        self.headroom.set(value)

    def set_pool_headroom(self, pool: str, value: float) -> None:
        self.pool_headroom.labels(pool=pool).set(float(value))

    def set_phase(self, phase: str) -> None:
        value = getattr(phase, "value", phase)
        for known in KNOWN_PHASES:
            self.gate_phase.labels(phase=known).set(1 if known == value else 0)

    def emergency(self, reason: str) -> None:
        self.emergency_total.labels(reason=reason).inc()

    def gate_write_failure(self) -> None:
        self.gate_write_failures.inc()

    def emergency_publish_failure(self) -> None:
        self.emergency_publish_failures.inc()

    def observe_cycle(self, seconds: float) -> None:
        del seconds
        self.cycles.inc()

    def cycle_error(self) -> None:
        self.cycle_errors.inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)