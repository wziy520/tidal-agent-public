"""Task-event fan-out adapter that keeps the dispatch queue in sync.

The runner applies its transition chains directly to the shared task store
(``CHECKPOINTED -> PREEMPTED -> QUEUED`` and ``FAILED -> QUEUED``), but the
scheduler-owned queue row was closed at dispatch time.  This adapter observes
the published ``TaskEvent`` stream and performs the queue-side compensation:

* ``to_state == QUEUED`` -> reopen the row (honouring ``run_after`` backoff);
* terminal states -> close the row so cancelled/expired tasks cannot be
  claimed again.

It is deliberately side-effect free with respect to the task store: the
state machine remains the single writer of task state.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, Protocol

from tidal.models import TaskEvent
from tidal.statemachine import TERMINAL, TaskState

logger = logging.getLogger(__name__)


class QueueStoreLike(Protocol):
    async def requeue_task(
        self, task_id: str, *, run_after: datetime | None = None
    ) -> bool: ...

    async def complete(self, task_id: str) -> None: ...


class MetadataLike(Protocol):
    async def get(self, task_id: str) -> Any | None: ...


class QueueLifecycleSink:
    """Publish events downstream, then reconcile the dispatch queue row."""

    def __init__(
        self,
        inner: Any,
        queue: QueueStoreLike,
        metadata: MetadataLike | None = None,
    ) -> None:
        self._inner = inner
        self._queue = queue
        self._metadata = metadata

    async def publish(self, event: TaskEvent) -> None:
        await self._inner.publish(event)
        try:
            await self._reconcile(event)
        except Exception:  # noqa: BLE001 - queue repair must not drop events
            logger.warning(
                "queue_lifecycle_reconcile_failed",
                extra={"task_id": event.task_id, "to_state": event.to_state.value},
                exc_info=True,
            )

    async def _reconcile(self, event: TaskEvent) -> None:
        if event.to_state is TaskState.QUEUED:
            run_after = await self._retry_after(event.task_id, event.ts)
            await self._queue.requeue_task(event.task_id, run_after=run_after)
            return
        if event.to_state in TERMINAL:
            await self._queue.complete(event.task_id)

    async def _retry_after(
        self, task_id: str, event_ts: datetime
    ) -> datetime | None:
        if self._metadata is None:
            return None
        meta = await self._metadata.get(task_id)
        retry_after = getattr(meta, "retry_after", None)
        if retry_after is not None and retry_after > event_ts:
            return retry_after
        return None