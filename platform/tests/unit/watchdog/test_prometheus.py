"""W-01: Prometheus HTTP client parsing, freshness and concurrency."""

from __future__ import annotations

import asyncio
import math
from datetime import timedelta

import httpx

from services.watchdog.prometheus import PrometheusClient, PromResult
from tests.conftest import FIXED_NOW


class FakeResponse:
    def __init__(self, status_code=200, payload=None) -> None:
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class FakeHttpClient:
    def __init__(self, responses) -> None:
        self._responses = list(responses)
        self.requests: list[tuple[str, dict]] = []
        self.active = 0
        self.max_active = 0
        self.delay = 0.0

    async def get(self, url: str, params=None) -> FakeResponse:
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        self.requests.append((url, params or {}))
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            response = self._responses.pop(0)
            if isinstance(response, Exception):
                raise response
            return response
        finally:
            self.active -= 1


def vector(values, ts=None) -> dict:
    timestamp = (ts or FIXED_NOW).timestamp()
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": {}, "value": [timestamp, str(value)]} for value in values],
        },
    }


def client(http, **kwargs) -> PrometheusClient:
    defaults = dict(timeout_s=3.0, stale_after_s=90)
    defaults.update(kwargs)
    return PrometheusClient(
        "http://prom", client=http, **defaults  # type: ignore[arg-type]
    )


async def test_instant__single_vector_value() -> None:
    http = FakeHttpClient([FakeResponse(payload=vector([0.42]))])
    result = await client(http).instant("up", now=FIXED_NOW)
    assert isinstance(result, PromResult)
    assert result.stale is False
    assert result.series == (0.42,)
    assert result.ts == FIXED_NOW
    _, params = http.requests[0]
    assert params["query"] == "up"
    assert float(params["time"]) == FIXED_NOW.timestamp()


async def test_instant__multiple_series_and_scalar_result_type() -> None:
    http = FakeHttpClient(
        [
            FakeResponse(payload=vector([1.0, 3.0], ts=FIXED_NOW - timedelta(seconds=5))),
            FakeResponse(
                payload={
                    "status": "success",
                    "data": {
                        "resultType": "scalar",
                        "result": [FIXED_NOW.timestamp(), "2.5"],
                    },
                }
            ),
        ]
    )
    prom = client(http)
    first = await prom.instant("q1", now=FIXED_NOW)
    second = await prom.instant("q2", now=FIXED_NOW)
    assert first.series == (1.0, 3.0)
    assert second.series == (2.5,)


async def test_instant__http_error__stale() -> None:
    result = await client(FakeHttpClient([FakeResponse(status_code=500)])).instant(
        "q", now=FIXED_NOW
    )
    assert result.stale is True
    assert result.series == ()
    assert result.error


async def test_instant__status_error_and_bad_json__stale() -> None:
    prom = client(
        FakeHttpClient(
            [
                FakeResponse(payload={"status": "error"}),
                FakeResponse(payload=ValueError("bad json")),
            ]
        )
    )
    assert (await prom.instant("q", now=FIXED_NOW)).stale is True
    assert (await prom.instant("q", now=FIXED_NOW)).stale is True


async def test_instant__empty_or_nonfinite_result__stale() -> None:
    empty = {"status": "success", "data": {"resultType": "vector", "result": []}}
    prom = client(
        FakeHttpClient(
            [
                FakeResponse(payload=empty),
                FakeResponse(payload=vector([math.nan])),
            ]
        )
    )
    assert (await prom.instant("q", now=FIXED_NOW)).stale is True
    assert (await prom.instant("q", now=FIXED_NOW)).stale is True


async def test_instant__old_sample__stale() -> None:
    http = FakeHttpClient(
        [FakeResponse(payload=vector([1.0], ts=FIXED_NOW - timedelta(seconds=91)))]
    )
    result = await client(http).instant("q", now=FIXED_NOW)
    assert result.stale is True
    assert "stale" in (result.error or "")


async def test_instant__timeout__stale_not_raised() -> None:
    http = FakeHttpClient([httpx.TimeoutException("slow")])
    result = await client(http).instant("q", now=FIXED_NOW)
    assert result.stale is True
    assert result.error


async def test_instant_many__isolated_failures_and_durations() -> None:
    http = FakeHttpClient(
        [
            FakeResponse(payload=vector([1.0])),
            FakeResponse(status_code=500),
            FakeResponse(payload=vector([3.0])),
        ]
    )
    prom = client(http)
    results = await prom.instant_many(
        {"a": "qa", "b": "qb", "c": "qc"}, now=FIXED_NOW
    )
    assert results["a"].series == (1.0,)
    assert results["b"].stale is True
    assert results["c"].series == (3.0,)
    assert set(prom.last_durations) == {"a", "b", "c"}


async def test_instant_many__concurrency_limit() -> None:
    http = FakeHttpClient([FakeResponse(payload=vector([1.0])) for _ in range(4)])
    http.delay = 0.01
    prom = client(http, max_concurrency=2)
    await prom.instant_many(
        {f"s{i}": "q" for i in range(4)}, now=FIXED_NOW
    )
    assert http.max_active <= 2
    assert http.max_active == 2


async def test_instant_many__unexpected_exception__stale_result() -> None:
    class BoomClient(FakeHttpClient):
        async def get(self, url, params=None):
            raise RuntimeError("boom")

    prom = client(BoomClient([]), max_concurrency=1)
    results = await prom.instant_many({"a": "q"}, now=FIXED_NOW)
    assert results["a"].stale is True


async def test_aclose__only_owned_client() -> None:
    class Closable:
        def __init__(self) -> None:
            self.closed = 0

        async def get(self, url, params=None):
            return FakeResponse(payload=vector([0]))

        async def aclose(self):
            self.closed += 1

    owned = Closable()
    prom = PrometheusClient("http://prom", client=owned)  # type: ignore[arg-type]
    await prom.aclose()
    assert owned.closed == 0