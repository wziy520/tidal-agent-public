"""RunMetadata repository (development in-memory implementation + protocol).

The production deployment swaps :class:`MemoryRunMetadataRepo` for a PG-backed
adapter that keeps the same protocol and optimistic-lock semantics.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Protocol

from services.runner.models import RunMetadata
from tidal.errors import Conflict


class RunMetadataRepo(Protocol):
    async def get(self, task_id: str) -> RunMetadata | None: ...

    async def save(self, meta: RunMetadata) -> None: ...

    async def by_job_name(self, job_name: str) -> RunMetadata | None: ...

    async def list_all(self) -> list[RunMetadata]: ...

    async def mark_drain(
        self, task_id: str, reason: str, deadline_at: datetime, now: datetime
    ) -> RunMetadata | None: ...

    async def record_heartbeat(
        self,
        task_id: str,
        ts: datetime,
        step: int,
        tokens: int,
        cpu_seconds: float,
        now: datetime,
        *,
        checkpoint_step: int | None = None,
        checkpoint_uri: str | None = None,
    ) -> RunMetadata | None: ...


class MemoryRunMetadataRepo:
    """In-memory repo with ``updated_at`` optimistic locking."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self.tasks: dict[str, RunMetadata] = {}
        self.heartbeat_writes = 0

    async def get(self, task_id: str) -> RunMetadata | None:
        async with self._lock:
            return self.tasks.get(task_id)

    async def save(self, meta: RunMetadata) -> None:
        async with self._lock:
            existing = self.tasks.get(meta.task_id)
            if existing is not None and meta.updated_at < existing.updated_at:
                raise Conflict(
                    f"stale run metadata for {meta.task_id}: "
                    f"{meta.updated_at.isoformat()} < {existing.updated_at.isoformat()}"
                )
            self.tasks[meta.task_id] = meta

    async def by_job_name(self, job_name: str) -> RunMetadata | None:
        async with self._lock:
            for meta in self.tasks.values():
                if meta.job_name == job_name:
                    return meta
            return None

    async def list_all(self) -> list[RunMetadata]:
        async with self._lock:
            return list(self.tasks.values())

    async def mark_drain(
        self, task_id: str, reason: str, deadline_at: datetime, now: datetime
    ) -> RunMetadata | None:
        async with self._lock:
            meta = self.tasks.get(task_id)
            if meta is None:
                return None
            updated = meta.with_drain(reason, deadline_at, now)
            self.tasks[task_id] = updated
            return updated

    async def record_heartbeat(
        self,
        task_id: str,
        ts: datetime,
        step: int,
        tokens: int,
        cpu_seconds: float,
        now: datetime,
        *,
        checkpoint_step: int | None = None,
        checkpoint_uri: str | None = None,
    ) -> RunMetadata | None:
        async with self._lock:
            meta = self.tasks.get(task_id)
            if meta is None:
                return None
            updated = meta.with_heartbeat(
                ts,
                step,
                tokens,
                cpu_seconds,
                now,
                checkpoint_step=checkpoint_step,
                checkpoint_uri=checkpoint_uri,
            )
            self.tasks[task_id] = updated
            self.heartbeat_writes += 1
            return updated