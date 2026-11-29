"""Contract ``MetricsSource`` implementation over Prometheus (W-03).

``query_signals`` never raises and never omits a registry signal: failures are
reported as the raw value corresponding to a zero margin, so any caller that
compares raw values against redlines sees a fail-closed result.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

from services.watchdog.signals import (
    DEFAULT_STALE_AFTER_S,
    SIGNAL_SPECS,
    SignalSpec,
    assemble_signals,
)


class PrometheusMetricsSource:
    def __init__(
        self,
        client: object,
        *,
        specs: tuple[SignalSpec, ...] = SIGNAL_SPECS,
        clock: Callable[[], datetime] | None = None,
        stale_after_s: int = DEFAULT_STALE_AFTER_S,
    ) -> None:
        self._client = client
        self._specs = specs
        self._clock = clock or (lambda: datetime.now(UTC))
        self._stale_after_s = stale_after_s

    async def query_signals(self) -> dict[str, float]:
        now = self._clock()
        try:
            results = await self._client.instant_many(  # type: ignore[attr-defined]
                {spec.name: spec.query for spec in self._specs}, now=now
            )
        except Exception:
            results = {}
        bundle = assemble_signals(
            results, now, specs=self._specs, stale_after_s=self._stale_after_s
        )
        return dict(bundle.values)