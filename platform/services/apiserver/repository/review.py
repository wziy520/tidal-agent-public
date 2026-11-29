"""Access-layer stores for the review workbench (Spec 15 §1/§2).

The domain contract keeps ``ReviewItem`` / ``ReviewAction`` / ``FeedbackRecord``
frozen; these stores only add persistence and sort orders.  A PostgreSQL
adapter can be swapped in through the same protocols later, matching the
existing distribution/settlement store pattern.
"""

from __future__ import annotations

import asyncio
from typing import Protocol, runtime_checkable

from tidal.models import FeedbackRecord, ReviewAction, ReviewItem


@runtime_checkable
class ReviewItemStore(Protocol):
    async def get(self, item_id: str) -> ReviewItem | None: ...

    async def get_by_task(self, task_id: str) -> ReviewItem | None: ...

    async def list(self) -> list[ReviewItem]: ...

    async def save(self, item: ReviewItem) -> None: ...


@runtime_checkable
class ReviewActionStore(Protocol):
    async def append(self, action: ReviewAction) -> None: ...

    async def list_for_task(self, task_id: str) -> list[ReviewAction]: ...

    async def list(self) -> list[ReviewAction]: ...


@runtime_checkable
class FeedbackStore(Protocol):
    async def append(self, record: FeedbackRecord) -> None: ...

    async def list_for_task(self, task_id: str) -> list[FeedbackRecord]: ...

    async def list(self) -> list[FeedbackRecord]: ...


class MemoryReviewItemStore:
    """In-memory review cards keyed by task (one artifact card per task)."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._by_id: dict[str, ReviewItem] = {}
        self._by_task: dict[str, ReviewItem] = {}

    async def get(self, item_id: str) -> ReviewItem | None:
        async with self._lock:
            return self._by_id.get(item_id)

    async def get_by_task(self, task_id: str) -> ReviewItem | None:
        async with self._lock:
            return self._by_task.get(task_id)

    async def list(self) -> list[ReviewItem]:
        async with self._lock:
            return list(self._by_id.values())

    async def save(self, item: ReviewItem) -> None:
        async with self._lock:
            previous = self._by_task.get(item.task_id)
            if previous is not None and previous.id != item.id:
                self._by_id.pop(previous.id, None)
            self._by_id[item.id] = item
            self._by_task[item.task_id] = item


class MemoryReviewActionStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._actions: list[ReviewAction] = []

    async def append(self, action: ReviewAction) -> None:
        async with self._lock:
            self._actions.append(action)

    async def list_for_task(self, task_id: str) -> list[ReviewAction]:
        async with self._lock:
            return [row for row in self._actions if row.task_id == task_id]

    async def list(self) -> list[ReviewAction]:
        async with self._lock:
            return list(self._actions)


class MemoryFeedbackStore:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: list[FeedbackRecord] = []

    async def append(self, record: FeedbackRecord) -> None:
        async with self._lock:
            self._records.append(record)

    async def list_for_task(self, task_id: str) -> list[FeedbackRecord]:
        async with self._lock:
            return [row for row in self._records if row.task_id == task_id]

    async def list(self) -> list[FeedbackRecord]:
        async with self._lock:
            return list(self._records)


__all__ = [
    "FeedbackStore",
    "MemoryFeedbackStore",
    "MemoryReviewActionStore",
    "MemoryReviewItemStore",
    "ReviewActionStore",
    "ReviewItemStore",
]