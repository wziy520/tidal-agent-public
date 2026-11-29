"""Prometheus HTTP client with freshness checks (W-01).

Every failure mode (HTTP error, non-success status, empty result, NaN/Inf,
stale sample timestamp) becomes a ``PromResult(stale=True, ...)``; neither
``instant`` nor ``instant_many`` raises for upstream failures.  The caller
decides how to fail closed.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

import httpx

logger = logging.getLogger(__name__)

QUERY_PATH = "/api/v1/query"
DEFAULT_TIMEOUT_S = 3.0
DEFAULT_STALE_AFTER_S = 90
DEFAULT_MAX_CONCURRENCY = 8


@dataclass(frozen=True)
class PromResult:
    series: tuple[float, ...] = ()
    ts: datetime | None = None
    stale: bool = False
    error: str | None = None

    @property
    def available(self) -> bool:
        return not self.stale and bool(self.series) and self.error is None


@dataclass
class _Parsed:
    series: list[float] = field(default_factory=list)
    ts: datetime | None = None


class PrometheusClient:
    def __init__(
        self,
        base_url: str,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        stale_after_s: int = DEFAULT_STALE_AFTER_S,
        client: object | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s
        self._stale_after_s = stale_after_s
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)
        self._max_concurrency = max(1, max_concurrency)
        self.last_durations: dict[str, float] = {}

    async def instant(self, query: str, *, now: datetime) -> PromResult:
        try:
            response = await self._client.get(  # type: ignore[attr-defined]
                f"{self._base_url}{QUERY_PATH}",
                params={"query": query, "time": str(now.timestamp())},
            )
        except Exception as exc:
            return PromResult(stale=True, error=f"{type(exc).__name__}: {exc}")
        return self._parse(response, now)

    async def instant_many(
        self, specs: Mapping[str, str], *, now: datetime
    ) -> dict[str, PromResult]:
        semaphore = asyncio.Semaphore(self._max_concurrency)

        async def one(name: str, query: str) -> tuple[str, PromResult]:
            started = time.monotonic()
            try:
                async with semaphore:
                    result = await self.instant(query, now=now)
            except Exception as exc:  # pragma: no cover - instant catches
                result = PromResult(stale=True, error=type(exc).__name__)
            finally:
                self.last_durations[name] = time.monotonic() - started
            return name, result

        gathered = await asyncio.gather(
            *(one(name, query) for name, query in specs.items()),
            return_exceptions=True,
        )
        results: dict[str, PromResult] = {}
        for item in gathered:
            if isinstance(item, BaseException):
                continue
            name, result = item
            results[name] = result
        return results

    def _parse(self, response: Any, now: datetime) -> PromResult:
        if int(getattr(response, "status_code", 0)) != 200:
            return PromResult(
                stale=True, error=f"http_{getattr(response, 'status_code', 0)}"
            )
        try:
            payload = response.json()
        except Exception as exc:
            return PromResult(stale=True, error=f"invalid_json: {type(exc).__name__}")
        if not isinstance(payload, dict) or payload.get("status") != "success":
            return PromResult(stale=True, error="prometheus_status_error")
        parsed = self._extract(payload.get("data", {}))
        if not parsed.series:
            return PromResult(stale=True, error="empty_result", ts=parsed.ts)
        if parsed.ts is None:
            return PromResult(stale=True, error="missing_timestamp")
        age = (now - parsed.ts).total_seconds()
        if age > self._stale_after_s:
            return PromResult(
                series=tuple(parsed.series), ts=parsed.ts, stale=True, error="stale_sample"
            )
        return PromResult(series=tuple(parsed.series), ts=parsed.ts)

    @staticmethod
    def _extract(data: dict[str, Any]) -> _Parsed:
        result_type = data.get("resultType")
        raw_result = data.get("result")
        parsed = _Parsed()
        if result_type == "scalar" and isinstance(raw_result, list):
            PrometheusClient._append_sample(parsed, raw_result)
            return parsed
        if result_type not in ("vector", "matrix") or not isinstance(raw_result, list):
            return parsed
        for item in raw_result:
            if not isinstance(item, dict):
                continue
            if result_type == "matrix":
                values = item.get("values") or []
                for sample in values:
                    PrometheusClient._append_sample(parsed, sample)
            else:
                PrometheusClient._append_sample(parsed, item.get("value"))
        return parsed

    @staticmethod
    def _append_sample(parsed: _Parsed, sample: Any) -> None:
        if not isinstance(sample, (list, tuple)) or len(sample) != 2:
            return
        timestamp, raw_value = sample
        try:
            value = float(raw_value)
            sample_ts = datetime.fromtimestamp(float(timestamp), tz=UTC)
        except (TypeError, ValueError, OSError):
            return
        if not math.isfinite(value):
            return
        parsed.series.append(value)
        if parsed.ts is None or sample_ts > parsed.ts:
            parsed.ts = sample_ts

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()  # type: ignore[attr-defined]