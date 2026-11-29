"""Reconciliation invariants and thin metrics adapters (T-LOAD-03).

The pure :func:`reconcile` function is the authoritative no-loss/no-duplicate
check; the HTTP/DB collectors below are deliberately thin so they can be
swapped for fakes in CI.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

from loadgen.model import PENDING_STATES, TERMINAL_STATES, RunResult


@dataclass(frozen=True)
class ReconcileReport:
    submitted: int
    total_results: int
    counts: tuple[tuple[str, int], ...]
    missing: tuple[str, ...]
    duplicates: tuple[str, ...]
    balanced: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "submitted": self.submitted,
            "total_results": self.total_results,
            "counts": dict(self.counts),
            "missing": list(self.missing),
            "duplicates": list(self.duplicates),
            "balanced": self.balanced,
        }


def reconcile(
    submitted_ids: Iterable[str], results: Iterable[RunResult]
) -> ReconcileReport:
    """Check ``submitted == terminal + pending`` and one result per task."""

    submitted = list(submitted_ids)
    outcomes = list(results)
    submitted_set = set(submitted)
    counter = Counter(result.state for result in outcomes)
    ids = [result.task_id for result in outcomes]
    id_counter = Counter(ids)
    duplicates = tuple(sorted(task_id for task_id, count in id_counter.items() if count > 1))
    missing = tuple(sorted(submitted_set - set(ids)))
    unknown = tuple(sorted(set(ids) - submitted_set))
    balanced = (
        not missing
        and not duplicates
        and not unknown
        and len(submitted_set) == len(submitted)
        and len(outcomes) == len(submitted_set)
    )
    unknown_states = set(counter) - TERMINAL_STATES - PENDING_STATES
    if unknown_states:  # pragma: no cover - guarded by RunResult validation
        balanced = False
    return ReconcileReport(
        submitted=len(submitted),
        total_results=len(outcomes),
        counts=tuple(sorted(counter.items())),
        missing=missing,
        duplicates=duplicates,
        balanced=balanced,
    )


@dataclass(frozen=True)
class MetricSample:
    name: str
    labels: tuple[tuple[str, str], ...]
    value: float


def parse_prometheus_text(payload: str) -> tuple[MetricSample, ...]:
    """Minimal Prometheus text parser used by the real-cluster collector."""

    samples: list[MetricSample] = []
    for raw_line in payload.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            head, value_text = line.rsplit(" ", 1)
        except ValueError:
            continue
        labels: list[tuple[str, str]] = []
        name = head
        if "{" in head:
            name, _, rest = head.partition("{")
            rest = rest.rstrip("}")
            for item in rest.split(","):
                key, _, value = item.partition("=")
                labels.append((key.strip(), value.strip().strip('"')))
        try:
            samples.append(MetricSample(name, tuple(labels), float(value_text)))
        except ValueError:
            continue
    return tuple(samples)


class PrometheusScraper:
    """Read-only PromQL/text scrape adapter (real mode only)."""

    def __init__(self, base_url: str, *, timeout_s: float = 5.0) -> None:
        self._base_url = base_url.rstrip("/")
        self._timeout_s = timeout_s

    async def query(self, expression: str) -> float:
        import httpx

        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            response = await client.get(
                f"{self._base_url}/api/v1/query", params={"query": expression}
            )
            response.raise_for_status()
            payload = response.json()
        result = payload.get("data", {}).get("result", [])
        if not result:
            raise ValueError(f"no data for query: {expression}")
        return float(result[0]["value"][1])

    async def scrape(self, path: str = "/metrics") -> tuple[MetricSample, ...]:
        import httpx

        async with httpx.AsyncClient(timeout=self._timeout_s) as client:
            response = await client.get(f"{self._base_url}{path}")
            response.raise_for_status()
            return parse_prometheus_text(response.text)


class DatabaseReconciler:
    """PG-backed reconciliation query adapter (asyncpg in real mode)."""

    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    async def fetch_states(self) -> Mapping[str, str]:
        import asyncpg

        connection = await asyncpg.connect(self._dsn)
        try:
            rows = await connection.fetch("SELECT id, state FROM tasks")
        finally:
            await connection.close()
        return {str(row["id"]): str(row["state"]) for row in rows}

    async def fetch_events(self) -> list[dict[str, Any]]:
        import asyncpg

        connection = await asyncpg.connect(self._dsn)
        try:
            rows = await connection.fetch(
                "SELECT task_id, from_state, to_state, ts FROM task_events ORDER BY ts"
            )
        finally:
            await connection.close()
        return [json.loads(json.dumps(dict(row), default=str)) for row in rows]