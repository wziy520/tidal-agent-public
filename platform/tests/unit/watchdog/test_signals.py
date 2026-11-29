"""W-02: signal registry, PromQL shape, reduction and fail-closed assembly."""

from __future__ import annotations

import math
from datetime import timedelta

import pytest

from services.watchdog.prometheus import PromResult
from services.watchdog.signals import (
    DIRECTIONS,
    MINING_SPECS,
    REDLINES,
    REQUIRED_SIGNALS,
    SIGNAL_BY_NAME,
    SIGNAL_SPECS,
    TRAINING_DIRECTIONS,
    TRAINING_REDLINES,
    TRAINING_REQUIRED_SIGNALS,
    TRAINING_SIGNAL_BY_NAME,
    TRAINING_SPECS,
    SignalBundle,
    assemble_signals,
    detect_mining,
    reduce_series,
)
from tests.conftest import FIXED_NOW


def test_registry__covers_all_required_signals() -> None:
    assert set(SIGNAL_BY_NAME) == set(REDLINES) == set(DIRECTIONS)
    assert set(SIGNAL_BY_NAME) == REQUIRED_SIGNALS
    assert {spec.name for spec in SIGNAL_SPECS} == set(SIGNAL_BY_NAME)


def test_slo_redlines__relaxed_defaults() -> None:
    # D-019 (Q-004): relaxed inference redlines.
    assert REDLINES["ttft_p99_s"] == 5.0
    assert REDLINES["tpot_p99_s"] == 0.200
    assert REDLINES["error_ratio"] == 0.01


def test_training_registry__psi_stall_throughput_no_ttft() -> None:
    assert set(TRAINING_SIGNAL_BY_NAME) == set(TRAINING_REDLINES)
    assert set(TRAINING_SIGNAL_BY_NAME) == set(TRAINING_DIRECTIONS)
    assert set(TRAINING_SIGNAL_BY_NAME) == TRAINING_REQUIRED_SIGNALS
    assert {spec.name for spec in TRAINING_SPECS} == {
        "training_psi_cpu",
        "training_dataloader_stall_s",
        "training_throughput_degradation_ratio",
    }
    assert "ttft_p99_s" not in TRAINING_SIGNAL_BY_NAME
    assert "tpot_p99_s" not in TRAINING_SIGNAL_BY_NAME


@pytest.mark.parametrize(
    ("signal", "metric", "windowed"),
    [
        ("ttft_p99_s", "vllm:time_to_first_token_seconds_bucket", True),
        ("tpot_p99_s", "vllm:inter_token_latency_seconds_bucket", True),
        ("queue_depth", "vllm:num_requests_waiting", False),
        ("kv_free_ratio", "vllm:gpu_cache_usage_perc", False),
        ("psi_cpu", "node_pressure_cpu_waiting_seconds_total", True),
        ("error_ratio", "tidal_llm_requests_total", True),
    ],
)
def test_queries__metric_names_and_windows(signal: str, metric: str, windowed: bool) -> None:
    query = SIGNAL_BY_NAME[signal].query
    assert metric in query
    assert ("[5m]" in query) is windowed


def test_kv_query__converts_used_to_free() -> None:
    query = SIGNAL_BY_NAME["kv_free_ratio"].query
    assert query.strip().startswith("1 -")


def test_reducers__sum_max_avg_and_nonfinite() -> None:
    assert reduce_series((1.0, 2.0, 3.0), "sum") == 6.0
    assert reduce_series((1.0, 2.0, 3.0), "max") == 3.0
    assert reduce_series((1.0, 2.0, 3.0), "avg") == 2.0
    assert reduce_series((1.0, math.nan), "max") == 1.0
    assert reduce_series((), "sum") is None
    assert reduce_series((math.inf,), "sum") is None


def test_fail_value__direction_specific() -> None:
    assert SIGNAL_BY_NAME["ttft_p99_s"].fail_value == REDLINES["ttft_p99_s"]
    assert SIGNAL_BY_NAME["kv_free_ratio"].fail_value == 0.0


def test_assemble__all_available__raw_values() -> None:
    results = {
        name: PromResult(series=(value,), ts=FIXED_NOW, stale=False)
        for name, value in {
            "ttft_p99_s": 0.4,
            "tpot_p99_s": 0.03,
            "error_ratio": 0.001,
            "queue_depth": 10.0,
            "kv_free_ratio": 0.7,
            "cpu_free_ratio": 0.6,
            "mem_free_ratio": 0.8,
            "psi_cpu": 0.02,
        }.items()
    }
    bundle = assemble_signals(results, FIXED_NOW)
    assert isinstance(bundle, SignalBundle)
    assert bundle.stale_signals == ()
    assert bundle.values["ttft_p99_s"] == 0.4


def test_assemble__missing_and_stale__fail_closed_values() -> None:
    results = {
        "ttft_p99_s": PromResult(series=(0.5,), ts=FIXED_NOW),
        "queue_depth": PromResult(stale=True, error="timeout"),
    }
    bundle = assemble_signals(results, FIXED_NOW)
    assert bundle.values["ttft_p99_s"] == 0.5
    assert bundle.values["tpot_p99_s"] == REDLINES["tpot_p99_s"]
    assert bundle.values["kv_free_ratio"] == 0.0
    assert "tpot_p99_s" in bundle.stale_signals
    assert "queue_depth" in bundle.stale_signals
    assert "kv_free_ratio" in bundle.stale_signals


def test_assemble__old_result_timestamp__stale() -> None:
    results = {
        "ttft_p99_s": PromResult(
            series=(0.5,), ts=FIXED_NOW - timedelta(seconds=120)
        )
    }
    bundle = assemble_signals(results, FIXED_NOW, stale_after_s=90)
    assert "ttft_p99_s" in bundle.stale_signals
    assert bundle.values["ttft_p99_s"] == REDLINES["ttft_p99_s"]


def test_assemble__nonfinite_series__stale() -> None:
    results = {"ttft_p99_s": PromResult(series=(math.nan,), ts=FIXED_NOW)}
    bundle = assemble_signals(results, FIXED_NOW)
    assert "ttft_p99_s" in bundle.stale_signals


def test_mining_specs__queries() -> None:
    names = {spec.name for spec in MINING_SPECS}
    assert names == {"agent_cpu_usage_ratio", "llm_requests_per_s"}
    for spec in MINING_SPECS:
        assert spec.query


def test_detect_mining__saturated_cpu_and_zero_llm_calls() -> None:
    assert detect_mining(0.95, 0.0) is True
    assert detect_mining(0.95, 2.0) is False
    assert detect_mining(0.40, 0.0) is False