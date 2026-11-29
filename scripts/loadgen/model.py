"""Frozen load-generation models (01a contract states, no I/O)."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

TASK_TYPES: tuple[str, ...] = ("code_dev", "code_eval", "review", "doc", "data")
TERMINAL_STATES: frozenset[str] = frozenset(
    {"SUCCEEDED", "FAILED", "CANCELLED", "EXPIRED"}
)
PENDING_STATES: frozenset[str] = frozenset(
    {"QUEUED", "ADMITTED", "RUNNING", "CHECKPOINTED", "PREEMPTED"}
)
DEFAULT_TASK_TYPE_WEIGHTS: tuple[tuple[str, float], ...] = (
    ("code_dev", 0.30),
    ("code_eval", 0.30),
    ("review", 0.15),
    ("doc", 0.15),
    ("data", 0.10),
)
DEFAULT_RESOURCE_MIX: tuple[tuple[float, float, float], ...] = (
    (2.0, 4.0, 0.80),
    (4.0, 8.0, 0.10),
    (1.0, 2.0, 0.10),
)


def _require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class LoadProfile:
    """Declarative scenario knobs; validation is fail-fast at construction."""

    tenants: int = 200
    tasks: int = 10_000
    rate_per_s: float = 1.7
    burst_rate_per_s: float = 5.1
    ramp_s: float = 300.0
    steady_s: float = 5400.0
    burst_s: float = 300.0
    max_running: int = 1000
    initial_backlog: int = 0
    admission_interval_s: float = 5.0
    batch_max: int = 500
    seed: int = 42
    zipf_s: float = 1.1
    duration_median_s: float = 600.0
    duration_sigma: float = 0.8
    deadline_ratio: float = 0.2
    retryable_fail_rate: float = 0.05
    fatal_fail_rate: float = 0.02
    max_attempts: int = 3
    max_preemptions: int = 10
    preempt_interval_s: float = 600.0
    preempt_fraction: float = 0.05
    window_open: bool = True
    task_type_weights: tuple[tuple[str, float], ...] = field(
        default=DEFAULT_TASK_TYPE_WEIGHTS
    )
    resource_mix: tuple[tuple[float, float, float], ...] = field(
        default=DEFAULT_RESOURCE_MIX
    )

    def __post_init__(self) -> None:
        _require(self.tasks > 0, "tasks must be > 0")
        _require(self.tenants > 0, "tenants must be > 0")
        _require(self.rate_per_s > 0, "rate_per_s must be > 0")
        _require(
            self.burst_rate_per_s >= self.rate_per_s,
            "burst_rate_per_s must be >= rate_per_s",
        )
        _require(self.max_running > 0, "max_running must be > 0")
        _require(self.initial_backlog >= 0, "initial_backlog must be >= 0")
        _require(
            self.initial_backlog <= self.tasks,
            "initial_backlog must not exceed tasks",
        )
        _require(self.ramp_s >= 0, "ramp_s must be >= 0")
        _require(self.steady_s > 0, "steady_s must be > 0")
        _require(self.burst_s >= 0, "burst_s must be >= 0")
        _require(self.admission_interval_s > 0, "admission_interval_s must be > 0")
        _require(self.batch_max > 0, "batch_max must be > 0")
        _require(self.seed >= 0, "seed must be >= 0")
        _require(self.zipf_s > 0, "zipf_s must be > 0")
        _require(self.duration_median_s > 0, "duration_median_s must be > 0")
        _require(self.duration_sigma >= 0, "duration_sigma must be >= 0")
        _require(0.0 <= self.deadline_ratio <= 1.0, "deadline_ratio must be in [0, 1]")
        for name in ("retryable_fail_rate", "fatal_fail_rate", "preempt_fraction"):
            value = getattr(self, name)
            _require(0.0 <= value <= 1.0, f"{name} must be in [0, 1]")
        _require(
            self.retryable_fail_rate + self.fatal_fail_rate <= 1.0,
            "failure rates must sum to <= 1",
        )
        _require(self.max_attempts >= 1, "max_attempts must be >= 1")
        _require(self.max_preemptions >= 0, "max_preemptions must be >= 0")
        _require(self.preempt_interval_s >= 0, "preempt_interval_s must be >= 0")
        _require(bool(self.task_type_weights), "task_type_weights must not be empty")
        _require(bool(self.resource_mix), "resource_mix must not be empty")
        for task_type, weight in self.task_type_weights:
            _require(task_type in TASK_TYPES, f"unknown task type: {task_type}")
            _require(weight > 0, "task type weights must be > 0")
        for cpu, mem, weight in self.resource_mix:
            _require(cpu > 0 and mem > 0, "resource requests must be > 0")
            _require(weight > 0, "resource weights must be > 0")
        _require(
            math.isclose(
                sum(weight for _, weight in self.task_type_weights), 1.0, abs_tol=1e-6
            ),
            "task_type_weights must sum to 1",
        )
        _require(
            math.isclose(sum(weight for *_, weight in self.resource_mix), 1.0, abs_tol=1e-6),
            "resource_mix weights must sum to 1",
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "tenants": self.tenants,
            "tasks": self.tasks,
            "rate_per_s": self.rate_per_s,
            "burst_rate_per_s": self.burst_rate_per_s,
            "ramp_s": self.ramp_s,
            "steady_s": self.steady_s,
            "burst_s": self.burst_s,
            "max_running": self.max_running,
            "initial_backlog": self.initial_backlog,
            "admission_interval_s": self.admission_interval_s,
            "batch_max": self.batch_max,
            "seed": self.seed,
            "zipf_s": self.zipf_s,
            "duration_median_s": self.duration_median_s,
            "duration_sigma": self.duration_sigma,
            "deadline_ratio": self.deadline_ratio,
            "retryable_fail_rate": self.retryable_fail_rate,
            "fatal_fail_rate": self.fatal_fail_rate,
            "max_attempts": self.max_attempts,
            "max_preemptions": self.max_preemptions,
            "preempt_interval_s": self.preempt_interval_s,
            "preempt_fraction": self.preempt_fraction,
            "window_open": self.window_open,
            "task_type_weights": [list(item) for item in self.task_type_weights],
            "resource_mix": [list(item) for item in self.resource_mix],
        }


@dataclass(frozen=True)
class LoadTask:
    """One synthetic task scheduled for admission."""

    id: str
    index: int
    tenant_id: str
    task_type: str
    est_cpu: float
    est_mem_gb: float
    duration_s: float
    arrival_s: float
    deadline_s: float | None
    priority: int
    preloaded: bool = False


@dataclass(frozen=True)
class ArrivalPlan:
    """Deterministic arrival schedule plus its reproducibility digest."""

    profile: LoadProfile
    tasks: tuple[LoadTask, ...]
    digest: str
    steady_count: int
    measured_burst_peak_per_s: float
    tenant_distribution: tuple[tuple[str, float], ...]
    total_arrivals: int
    scheduled_arrivals: int

    @property
    def preloaded(self) -> int:
        return sum(1 for task in self.tasks if task.preloaded)


@dataclass(frozen=True)
class RunResult:
    """Final (or snapshot) outcome for one synthetic task."""

    task_id: str
    state: str
    attempts: int = 0
    preemptions: int = 0
    checkpoint_step: int = 0
    resumed: bool = False
    scheduling_latency_s: float | None = None
    resume_latency_s: float | None = None
    finished_at_s: float | None = None

    def __post_init__(self) -> None:
        _require(
            self.state in TERMINAL_STATES | PENDING_STATES,
            f"unknown state: {self.state}",
        )