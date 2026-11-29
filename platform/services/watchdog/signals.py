"""Signal registry, reductions and fail-closed assembly (W-02).

The registry is the single source of truth for redlines and directions.
Missing, stale or non-finite signals are replaced by the raw value that maps
to a zero margin: ``redline`` for ``lower_better``, ``0`` for
``higher_better``.  Headroom composition then naturally fails closed.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from services.watchdog.prometheus import PromResult
from tidal.headroom import Direction

Reducer = Literal["sum", "max", "avg"]
DEFAULT_STALE_AFTER_S = 90


@dataclass(frozen=True)
class SignalSpec:
    name: str
    query: str
    reducer: Reducer
    direction: Direction
    redline: float
    unit: str = ""

    @property
    def fail_value(self) -> float:
        return self.redline if self.direction == "lower_better" else 0.0


@dataclass(frozen=True)
class SignalBundle:
    values: dict[str, float]
    stale_signals: tuple[str, ...]
    missing_signals: tuple[str, ...]
    ts: datetime


SIGNAL_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec(
        "ttft_p99_s",
        'histogram_quantile(0.99, sum by (le) '
        '(rate(vllm:time_to_first_token_seconds_bucket{model_name=~"$model"}[5m])))',
        "max",
        "lower_better",
        5.0,  # D-019: relaxed redline (Q-004)
        "s",
    ),
    SignalSpec(
        "tpot_p99_s",
        "histogram_quantile(0.99, sum by (le) "
        '(rate(vllm:inter_token_latency_seconds_bucket{model_name=~"$model"}[5m])))',
        "max",
        "lower_better",
        0.200,  # D-019: 200ms (Q-004)
        "s",
    ),
    SignalSpec(
        "error_ratio",
        "sum(rate(tidal_llm_requests_total{code=~\"5..\"}[5m])) "
        "/ clamp_min(sum(rate(tidal_llm_requests_total[5m])), 1)",
        "max",
        "lower_better",
        0.01,  # D-019: 1% (Q-004)
        "ratio",
    ),
    SignalSpec(
        "queue_depth",
        "sum(vllm:num_requests_waiting)",
        "max",
        "lower_better",
        64.0,
        "requests",
    ),
    SignalSpec(
        "kv_free_ratio",
        "1 - max(vllm:gpu_cache_usage_perc)",
        "max",
        "higher_better",
        0.50,
        "ratio",
    ),
    SignalSpec(
        "cpu_free_ratio",
        '1 - max(avg by (instance) '
        '(rate(node_cpu_seconds_total{mode!="idle",pool="inference"}[5m])))',
        "max",
        "higher_better",
        0.50,
        "ratio",
    ),
    SignalSpec(
        "mem_free_ratio",
        'max(node_memory_MemAvailable_bytes{pool="inference"}) '
        '/ max(node_memory_MemTotal_bytes{pool="inference"})',
        "max",
        "higher_better",
        0.50,
        "ratio",
    ),
    SignalSpec(
        "psi_cpu",
        'max(rate(node_pressure_cpu_waiting_seconds_total{pool="inference"}[5m]))',
        "max",
        "lower_better",
        0.10,
        "ratio",
    ),
)

# Training node pool (D-013/D-019): CPU PSI, dataloader stalls and throughput
# degradation.  Training has no TTFT/TPOT signals; its headroom is computed
# independently and composed with inference via ``min``.
TRAINING_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec(
        "training_psi_cpu",
        'max(rate(node_pressure_cpu_waiting_seconds_total'
        '{pool="training"}[5m]))',
        "max",
        "lower_better",
        0.10,
        "ratio",
    ),
    SignalSpec(
        "training_dataloader_stall_s",
        "max(tidal_training_dataloader_stall_seconds)",
        "max",
        "lower_better",
        2.0,
        "s",
    ),
    SignalSpec(
        "training_throughput_degradation_ratio",
        "max(tidal_training_throughput_degradation_ratio)",
        "max",
        "lower_better",
        0.30,
        "ratio",
    ),
)

# Auxiliary signals used only for the mining golden-signal heuristic.
MINING_SPECS: tuple[SignalSpec, ...] = (
    SignalSpec(
        "agent_cpu_usage_ratio",
        'max(avg by (instance) (rate(container_cpu_usage_seconds_total'
        '{namespace=~"tidal-.*"}[5m])))',
        "max",
        "higher_better",
        1.0,
        "ratio",
    ),
    SignalSpec(
        "llm_requests_per_s",
        "sum(rate(model_gateway_requests_total[5m]))",
        "sum",
        "higher_better",
        1.0,
        "req/s",
    ),
)

SIGNAL_BY_NAME: dict[str, SignalSpec] = {spec.name: spec for spec in SIGNAL_SPECS}
REDLINES: dict[str, float] = {spec.name: spec.redline for spec in SIGNAL_SPECS}
DIRECTIONS: dict[str, str] = {spec.name: spec.direction for spec in SIGNAL_SPECS}
REQUIRED_SIGNALS: frozenset[str] = frozenset(SIGNAL_BY_NAME)

TRAINING_SIGNAL_BY_NAME: dict[str, SignalSpec] = {
    spec.name: spec for spec in TRAINING_SPECS
}
TRAINING_REDLINES: dict[str, float] = {
    spec.name: spec.redline for spec in TRAINING_SPECS
}
TRAINING_DIRECTIONS: dict[str, str] = {
    spec.name: spec.direction for spec in TRAINING_SPECS
}
TRAINING_REQUIRED_SIGNALS: frozenset[str] = frozenset(TRAINING_SIGNAL_BY_NAME)


def reduce_series(series: Sequence[float], reducer: Reducer) -> float | None:
    """Reduce finite samples; return ``None`` when nothing usable remains."""

    finite = [float(value) for value in series if math.isfinite(float(value))]
    if not finite:
        return None
    if reducer == "sum":
        return float(sum(finite))
    if reducer == "avg":
        return float(sum(finite) / len(finite))
    return float(max(finite))


def _spec_value(
    spec: SignalSpec,
    result: PromResult | None,
    now: datetime,
    stale_after_s: int,
) -> tuple[float | None, bool]:
    if result is None or result.stale or result.error is not None:
        return None, True
    if result.ts is None or (now - result.ts).total_seconds() > stale_after_s:
        return None, True
    reduced = reduce_series(result.series, spec.reducer)
    if reduced is None or not math.isfinite(reduced):
        return None, True
    return reduced, False


def assemble_signals(
    results: Mapping[str, PromResult],
    now: datetime,
    *,
    specs: Sequence[SignalSpec] = SIGNAL_SPECS,
    stale_after_s: int = DEFAULT_STALE_AFTER_S,
) -> SignalBundle:
    values: dict[str, float] = {}
    stale: list[str] = []
    missing: list[str] = []
    for spec in specs:
        result = results.get(spec.name)
        if result is None:
            missing.append(spec.name)
        value, is_stale = _spec_value(spec, result, now, stale_after_s)
        if is_stale:
            value = spec.fail_value
            stale.append(spec.name)
        values[spec.name] = float(value)  # type: ignore[arg-type]
    return SignalBundle(
        values=values,
        stale_signals=tuple(stale),
        missing_signals=tuple(missing),
        ts=now,
    )


def detect_mining(
    cpu_usage_ratio: float,
    llm_requests_per_s: float,
    *,
    cpu_threshold: float = 0.9,
    llm_threshold: float = 1e-9,
) -> bool:
    """Golden signal: CPU saturated AND zero LLM calls (research/04)."""

    if not math.isfinite(cpu_usage_ratio) or not math.isfinite(llm_requests_per_s):
        return False
    return cpu_usage_ratio >= cpu_threshold and llm_requests_per_s <= llm_threshold