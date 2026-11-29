"""W-03: contract ``MetricsSource`` implementation over Prometheus."""

from __future__ import annotations

from datetime import timedelta

from services.watchdog.metrics_source import PrometheusMetricsSource
from services.watchdog.prometheus import PromResult
from services.watchdog.signals import REDLINES, SIGNAL_SPECS
from tests.conftest import FIXED_NOW


class FakeClient:
    def __init__(self, results=None, error: Exception | None = None) -> None:
        self._results = results or {}
        self._error = error
        self.calls = 0

    async def instant_many(self, specs, *, now):
        self.calls += 1
        if self._error is not None:
            raise self._error
        return {
            name: self._results.get(
                name, PromResult(series=(0.5,), ts=FIXED_NOW)
            )
            for name in specs
        }


def all_results(value: float = 0.5) -> dict[str, PromResult]:
    return {spec.name: PromResult(series=(value,), ts=FIXED_NOW) for spec in SIGNAL_SPECS}


async def test_all_signals__returns_contract_dict() -> None:
    source = PrometheusMetricsSource(FakeClient(all_results()), clock=lambda: FIXED_NOW)
    signals = await source.query_signals()
    assert set(signals) == {spec.name for spec in SIGNAL_SPECS}
    assert all(value == 0.5 for value in signals.values())


async def test_partial_failure__failed_signal_fail_closed() -> None:
    results = all_results()
    results["kv_free_ratio"] = PromResult(stale=True, error="timeout")
    source = PrometheusMetricsSource(FakeClient(results), clock=lambda: FIXED_NOW)
    signals = await source.query_signals()
    assert signals["kv_free_ratio"] == 0.0
    assert signals["ttft_p99_s"] == 0.5


async def test_prometheus_down__no_exception_all_fail_closed() -> None:
    source = PrometheusMetricsSource(
        FakeClient(error=RuntimeError("down")), clock=lambda: FIXED_NOW
    )
    signals = await source.query_signals()
    assert signals["ttft_p99_s"] == REDLINES["ttft_p99_s"]
    assert signals["kv_free_ratio"] == 0.0


async def test_repeated_calls__no_state_leak() -> None:
    client = FakeClient(all_results())
    source = PrometheusMetricsSource(client, clock=lambda: FIXED_NOW)
    first = await source.query_signals()
    second = await source.query_signals()
    assert first == second
    assert client.calls == 2


async def test_stale_timestamp__fail_closed() -> None:
    results = all_results()
    results["ttft_p99_s"] = PromResult(
        series=(0.5,), ts=FIXED_NOW - timedelta(seconds=200)
    )
    source = PrometheusMetricsSource(FakeClient(results), clock=lambda: FIXED_NOW)
    signals = await source.query_signals()
    assert signals["ttft_p99_s"] == REDLINES["ttft_p99_s"]