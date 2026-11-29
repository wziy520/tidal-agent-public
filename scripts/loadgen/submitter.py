"""Submission adapters: in-memory fake and async HTTP client (US-020).

The HTTP adapter is deliberately thin; it uses the apiserver envelope contract
and ``Idempotency-Key`` so duplicate injection is safe.  Real-cluster runs must
pass ``--allow-prod`` explicitly (guard lives in the CLI).
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field

from loadgen.model import LoadTask

SUBMIT_PATH = "/api/v1/tasks"


@dataclass(frozen=True)
class SubmitStats:
    submitted: int
    failed: int
    duplicates: int
    retries: int


@dataclass
class InMemorySubmitter:
    """Idempotent fake used by unit tests and the fake-mode smoke path."""

    records: dict[str, LoadTask] = field(default_factory=dict)

    async def submit_all(
        self, tasks: Iterable[LoadTask], concurrency: int = 50
    ) -> SubmitStats:
        if concurrency <= 0:
            raise ValueError("concurrency must be > 0")
        submitted = 0
        duplicates = 0
        for task in tasks:
            if task.id in self.records:
                duplicates += 1
                continue
            self.records[task.id] = task
            submitted += 1
        return SubmitStats(
            submitted=submitted, failed=0, duplicates=duplicates, retries=0
        )


class HttpSubmitter:
    """Async apiserver client with idempotency keys and bounded retries."""

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        concurrency: int = 50,
        max_retries: int = 3,
        timeout_s: float = 10.0,
        client: object | None = None,
    ) -> None:
        if concurrency <= 0:
            raise ValueError("concurrency must be > 0")
        if max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        self._base_url = base_url.rstrip("/")
        self._token = token
        self._concurrency = concurrency
        self._max_retries = max_retries
        self._timeout_s = timeout_s
        self._client = client
        self._records: dict[str, LoadTask] = {}

    async def _post(self, task: LoadTask) -> int:
        import httpx

        payload = {
            "task_type": task.task_type,
            "title": f"loadgen-{task.index}",
            "params": {"loadgen": True},
            "priority": task.priority,
            "est_cpu": task.est_cpu,
            "est_mem_gb": task.est_mem_gb,
            "est_duration_s": int(task.duration_s),
        }
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Idempotency-Key": f"loadgen-{task.id}",
        }
        client = self._client
        owned = False
        if client is None:
            client = httpx.AsyncClient(timeout=self._timeout_s)
            owned = True
        try:
            for attempt in range(self._max_retries + 1):
                try:
                    response = await client.post(
                        f"{self._base_url}{SUBMIT_PATH}", json=payload, headers=headers
                    )
                except httpx.HTTPError:
                    if attempt == self._max_retries:
                        raise
                    await asyncio.sleep(0.2 * 2**attempt)
                    continue
                if response.status_code in {200, 201, 409}:
                    return response.status_code
                if response.status_code >= 500 and attempt < self._max_retries:
                    await asyncio.sleep(0.2 * 2**attempt)
                    continue
                return response.status_code
        finally:
            if owned:
                await client.aclose()  # type: ignore[union-attr]
        raise RuntimeError("unreachable")  # pragma: no cover

    async def submit_all(self, tasks: Iterable[LoadTask]) -> SubmitStats:
        semaphore = asyncio.Semaphore(self._concurrency)
        submitted = 0
        failed = 0
        duplicates = 0
        retries = 0

        async def worker(task: LoadTask) -> tuple[int, int]:
            nonlocal submitted, failed, duplicates, retries
            async with semaphore:
                if task.id in self._records:
                    duplicates += 1
                    return 0, 0
                try:
                    status = await self._post(task)
                except Exception:  # noqa: BLE001 - one task must not abort the soak
                    failed += 1
                    return 0, 0
                if status in {200, 201}:
                    self._records[task.id] = task
                    submitted += 1
                elif status == 409:
                    duplicates += 1
                else:
                    failed += 1
                return 0, 0

        await asyncio.gather(*(worker(task) for task in tasks))
        return SubmitStats(
            submitted=submitted, failed=failed, duplicates=duplicates, retries=retries
        )