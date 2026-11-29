"""Distribution record storage (memory adapter for tests/dev)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from pathlib import Path
from typing import Protocol

from tidal.distribution import DistributionRecord
from tidal.errors import Conflict, ValidationError


class DistributionStore(Protocol):
    async def get(self, record_id: str) -> DistributionRecord | None: ...

    async def save(self, record: DistributionRecord) -> None: ...

    async def list_by_task(self, task_id: str) -> list[DistributionRecord]: ...


class MemoryDistributionStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._items: dict[str, DistributionRecord] = {}

    async def get(self, record_id: str) -> DistributionRecord | None:
        async with self._lock:
            return self._items.get(record_id)

    async def save(self, record: DistributionRecord) -> None:
        async with self._lock:
            existing = self._items.get(record.id)
            if existing is not None and record.updated_at < existing.updated_at:
                raise Conflict(f"stale distribution update for {record.id}")
            self._items[record.id] = record

    async def list_by_task(self, task_id: str) -> list[DistributionRecord]:
        async with self._lock:
            records = [r for r in self._items.values() if r.task_id == task_id]
        records.sort(key=lambda r: (r.created_at.timestamp(), r.id))
        return records


class JsonDistributionStore:
    """Durable single-node store: survives restarts without PostgreSQL.

    Records are persisted atomically (temp file + fsync + replace) after every
    save, so a rolling restart no longer loses delivery state or re-pushes.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._items: dict[str, DistributionRecord] = self._load()

    def _load(self) -> dict[str, DistributionRecord]:
        if not self._path.exists():
            return {}
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
            return {
                str(key): DistributionRecord.model_validate(value)
                for key, value in document.items()
            }
        except (OSError, ValueError, TypeError) as exc:
            raise ValidationError(
                f"distribution state file is corrupt: {self._path}"
            ) from exc

    def _flush(self) -> None:
        payload = {
            key: record.model_dump(mode="json")
            for key, record in self._items.items()
        }
        descriptor, temp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=".distribution-", suffix=".json"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise

    async def get(self, record_id: str) -> DistributionRecord | None:
        async with self._lock:
            return self._items.get(record_id)

    async def save(self, record: DistributionRecord) -> None:
        async with self._lock:
            existing = self._items.get(record.id)
            if existing is not None and record.updated_at < existing.updated_at:
                raise Conflict(f"stale distribution update for {record.id}")
            self._items[record.id] = record
            self._flush()

    async def list_by_task(self, task_id: str) -> list[DistributionRecord]:
        async with self._lock:
            records = [r for r in self._items.values() if r.task_id == task_id]
        records.sort(key=lambda r: (r.created_at.timestamp(), r.id))
        return records


