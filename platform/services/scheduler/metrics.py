"""Prometheus metrics for the scheduler (Spec 01 §3.7)."""

from __future__ import annotations

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

KNOWN_PHASES = ("closed", "open", "paused_by_slo", "draining")


class SchedulerMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self._init_cycle_metrics()
        self._init_dispatch_metrics()
        self._init_preemption_metrics()
        self._init_state_metrics()
        for phase in KNOWN_PHASES:
            self.gate_phase.labels(phase=phase).set(0)

    def _init_cycle_metrics(self) -> None:
        registry = self.registry
        self.cycles = Counter(
            "tidal_scheduler_cycles_total", "Scheduler cycles", registry=registry
        )
        self.cycle_seconds = Histogram(
            "tidal_scheduler_cycle_seconds",
            "Scheduler cycle duration",
            registry=registry,
        )
        self.cycle_errors = Counter(
            "tidal_scheduler_cycle_errors_total",
            "Scheduler cycle errors",
            registry=registry,
        )
        self.admission_batch = Gauge(
            "tidal_scheduler_admission_batch",
            "Tasks selected for admission this cycle",
            registry=registry,
        )
        self.queue_claimed = Counter(
            "tidal_scheduler_queue_claimed_total",
            "Queue entries claimed from PG",
            registry=registry,
        )
        self.queue_reclaimed = Counter(
            "tidal_scheduler_queue_reclaimed_total",
            "Expired queue claims returned to QUEUED",
            registry=registry,
        )
        self.cq_patches = Counter(
            "tidal_scheduler_cq_patch_total",
            "ClusterQueue reconcile results",
            ["result"],
            registry=registry,
        )

    def _init_dispatch_metrics(self) -> None:
        registry = self.registry
        self.launch_failures = Counter(
            "tidal_scheduler_launch_failures_total",
            "Job launch failures",
            registry=registry,
        )
        self.launch_successes = Counter(
            "tidal_scheduler_launch_successes_total",
            "Job launches accepted by runner",
            registry=registry,
        )
        self.preemption_signals = Counter(
            "tidal_scheduler_preemption_signaled_total",
            "Drain signals sent for preemption",
            registry=registry,
        )
        self.preemption_failures = Counter(
            "tidal_scheduler_preemption_failures_total",
            "Drain signal failures",
            registry=registry,
        )
        self.event_failures = Counter(
            "tidal_scheduler_event_failures_total",
            "Event handling failures",
            registry=registry,
        )
        self.event_publish_failures = Counter(
            "tidal_scheduler_event_publish_failures_total",
            "Event sink publish failures",
            registry=registry,
        )

    def _init_preemption_metrics(self) -> None:
        registry = self.registry
        self.preemption_cancel_failures = Counter(
            "tidal_scheduler_preemption_cancel_failures_total",
            "Preemption cancel failures",
            registry=registry,
        )
        self.preemption_requeues = Counter(
            "tidal_scheduler_preemption_requeued_total",
            "Preempted tasks requeued",
            registry=registry,
        )
        self.window_publish_failures = Counter(
            "tidal_scheduler_window_publish_failures_total",
            "Window state cache write failures",
            registry=registry,
        )
        self.mining_alerts = Counter(
            "tidal_scheduler_mining_alerts_total",
            "Mining-suspect watchdog alerts",
            registry=registry,
        )

    def _init_state_metrics(self) -> None:
        registry = self.registry
        self.leader = Gauge(
            "tidal_scheduler_leader_is_leader",
            "1 when this instance holds the leader lock",
            registry=registry,
        )
        self.queue_depth = Gauge(
            "tidal_queue_depth",
            "QUEUED depth per tenant",
            ["tenant"],
            registry=registry,
        )
        self.headroom = Gauge(
            "tidal_headroom", "Latest headroom (min margin)", registry=registry
        )
        self.window_open = Gauge(
            "tidal_window_open",
            "1 when the admission window (calendar OR load watermark) is open",
            registry=registry,
        )
        self.watermark_active = Gauge(
            "tidal_watermark_active",
            "1 when the load watermark trigger is open",
            registry=registry,
        )
        self.watermark_usage = Gauge(
            "tidal_watermark_usage",
            "Cluster usage ratio used by the load watermark trigger",
            registry=registry,
        )
        self.gate_phase = Gauge(
            "tidal_scheduler_gate_phase",
            "Current window phase (1 for active)",
            ["phase"],
            registry=registry,
        )
        self.snapshot_publish_failures = Counter(
            "tidal_scheduler_snapshot_publish_failures_total",
            "Queue snapshot publish failures",
            registry=registry,
        )
        self.policy_version = Gauge(
            "tidal_scheduler_policy_version",
            "Hot-loaded scheduling policy version (0 = default)",
            registry=registry,
        )
        self.available_slots = Gauge(
            "tidal_scheduler_available_slots",
            "Admission slots available this cycle",
            registry=registry,
        )

    def observe_cycle(self, seconds: float) -> None:
        self.cycles.inc()
        self.cycle_seconds.observe(seconds)

    def cycle_error(self) -> None:
        self.cycle_errors.inc()

    def set_admission_batch(self, count: int) -> None:
        self.admission_batch.set(count)

    def set_queue_claimed(self, count: int) -> None:
        self.queue_claimed.inc(count)

    def set_queue_reclaimed(self, count: int) -> None:
        self.queue_reclaimed.inc(count)

    def launch_failure(self) -> None:
        self.launch_failures.inc()

    def launch_success(self) -> None:
        self.launch_successes.inc()

    def preemption_signaled(self, count: int = 1) -> None:
        self.preemption_signals.inc(count)

    def preemption_failure(self) -> None:
        self.preemption_failures.inc()

    def preemption_cancel_failure(self) -> None:
        self.preemption_cancel_failures.inc()

    def preemption_requeued(self, count: int = 1) -> None:
        self.preemption_requeues.inc(count)

    def cq_patch(self, result: str) -> None:
        self.cq_patches.labels(result=result).inc()

    def set_leader(self, is_leader: bool) -> None:
        self.leader.set(1 if is_leader else 0)

    def set_queue_depth(self, tenant: str, depth: int) -> None:
        self.queue_depth.labels(tenant=tenant).set(depth)

    def set_headroom(self, value: float) -> None:
        self.headroom.set(value)

    def set_window_open(self, is_open: bool) -> None:
        self.window_open.set(1 if is_open else 0)

    def set_watermark(self, active: bool, usage: float) -> None:
        self.watermark_active.set(1 if active else 0)
        self.watermark_usage.set(float(usage))

    def set_phase(self, phase: str) -> None:
        value = getattr(phase, "value", phase)
        for known in KNOWN_PHASES:
            self.gate_phase.labels(phase=known).set(1 if known == value else 0)

    def window_publish_failure(self) -> None:
        self.window_publish_failures.inc()

    def event_failure(self) -> None:
        self.event_failures.inc()

    def event_publish_failure(self) -> None:
        self.event_publish_failures.inc()

    def snapshot_publish_failure(self) -> None:
        self.snapshot_publish_failures.inc()

    def set_policy_version(self, version: int) -> None:
        self.policy_version.set(float(version))

    def set_available_slots(self, slots: int) -> None:
        self.available_slots.set(float(slots))

    def mining_alert(self) -> None:
        self.mining_alerts.inc()

    def render(self) -> bytes:
        return generate_latest(self.registry)