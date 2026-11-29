"""Distribution record storage used by the API layer (US-024/US-025)."""

from __future__ import annotations

import asyncio
from typing import Protocol, runtime_checkable

from tidal.distribution import DistributionRecord


@runtime_checkable
class DistributionStore(Protocol):
    async def get(self, record_id: str) -> DistributionRecord | None: ...

    async def list_for_task(self, task_id: str) -> list[DistributionRecord]: ...

    async def save(self, record: DistributionRecord) -> None: ...


class MemoryDistributionRepo:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: dict[str, DistributionRecord] = {}

    async def get(self, record_id: str) -> DistributionRecord | None:
        async with self._lock:
            return self._records.get(record_id)

    async def list_for_task(self, task_id: str) -> list[DistributionRecord]:
        async with self._lock:
            rows = [
                record
                for record in self._records.values()
                if record.task_id == task_id
            ]
        rows.sort(key=lambda record: (record.created_at, record.id))
        return rows

    async def save(self, record: DistributionRecord) -> None:
        async with self._lock:
            self._records[record.id] = record