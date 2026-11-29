"""Job informer: watch-only, resourceVersion resume, targeted Pod GETs.

Handler failures are *not* swallowed: the event is retried with backoff and,
after ``max_handler_attempts``, moved to a dead-letter list and counted so the
alerting pipeline can see it.  Silently dropping a terminal observation would
leave the task stuck in ADMITTED/RUNNING forever.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any, Protocol

from services.runner import metrics
from tidal.errors import UpstreamError

JOB_SELECTOR = "tidal.io/managed-by=tidal"
WATCH_TIMEOUT_S = 300
DEFAULT_MAX_HANDLER_ATTEMPTS = 3

logger = logging.getLogger(__name__)


class WatchGateway(Protocol):
    def stream_job_events(
        self, resource_version: str | None = None, timeout_seconds: int = WATCH_TIMEOUT_S
    ) -> AsyncIterator[dict[str, Any]]: ...


class EventHandler(Protocol):
    async def on_job_event(
        self, event_type: str, job: Mapping[str, Any]
    ) -> Any: ...


class JobInformer:
    def __init__(
        self,
        gateway: WatchGateway,
        handler: EventHandler,
        *,
        backoff_base_s: float = 1.0,
        max_backoff_s: float = 30.0,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        timeout_seconds: int = WATCH_TIMEOUT_S,
        max_handler_attempts: int = DEFAULT_MAX_HANDLER_ATTEMPTS,
        on_handler_error: Callable[[Mapping[str, Any], Exception, int], Any] | None = None,
    ) -> None:
        self._gateway = gateway
        self._handler = handler
        self._backoff_base_s = backoff_base_s
        self._max_backoff_s = max_backoff_s
        self._sleep = sleep
        self._timeout_seconds = timeout_seconds
        self._max_handler_attempts = max(1, max_handler_attempts)
        self._on_handler_error = on_handler_error
        self._stopped = False
        self._failures = 0
        self._pending: list[Mapping[str, Any]] = []
        self._attempts: dict[int, int] = {}
        self.dead_letters: list[Mapping[str, Any]] = []
        self.handler_failures = 0

    def request_stop(self) -> None:
        self._stopped = True

    @property
    def pending(self) -> tuple[Mapping[str, Any], ...]:
        return tuple(self._pending)

    async def handle_event(self, event: Mapping[str, Any]) -> None:
        await self._handler.on_job_event(
            str(event.get("type", "")), event.get("object", {})
        )

    async def _attempt(self, event: Mapping[str, Any]) -> bool:
        """Handle one event; queue a retry or dead-letter it on failure."""

        try:
            await self.handle_event(event)
            self._attempts.pop(id(event), None)
            return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - retried/dead-lettered explicitly
            self.handler_failures += 1
            attempts = self._attempts.get(id(event), 0) + 1
            self._notify("informer_event_failure", "retry")
            self._alert(event, exc, attempts)
            if attempts >= self._max_handler_attempts:
                self._attempts.pop(id(event), None)
                self.dead_letters.append(event)
                metrics.INFORMER_EVENT_FAILURES.labels(outcome="dead_letter").inc()
                logger.error(
                    "job_event_dead_lettered",
                    extra={"attempts": attempts, "event_type": event.get("type")},
                )
                return False
            self._attempts[id(event)] = attempts
            self._pending.append(event)
            metrics.INFORMER_EVENT_FAILURES.labels(outcome="retry").inc()
            logger.exception(
                "job_event_failed",
                extra={"attempts": attempts, "event_type": event.get("type")},
            )
            return False

    async def retry_pending(self) -> None:
        """Retry every queued event once (called between watch batches)."""

        pending, self._pending = self._pending, []
        for event in pending:
            await self._attempt(event)

    async def run(self, max_events: int | None = None) -> None:
        resource_version: str | None = None
        handled = 0
        while not self._stopped:
            if max_events is not None and handled >= max_events:
                return
            if self._pending:
                await self._sleep(self._backoff_base_s)
                if self._stopped:
                    return
                await self.retry_pending()
                continue
            try:
                async for event in self._gateway.stream_job_events(
                    resource_version, self._timeout_seconds
                ):
                    resource_version = self._next_rv(event, resource_version)
                    await self._attempt(event)
                    handled += 1
                    if self._stopped or (
                        max_events is not None and handled >= max_events
                    ):
                        return
                self._failures = 0
                if max_events is None:
                    await self._sleep(self._backoff_base_s)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - the watch must self-heal
                # P1-4: only UpstreamError used to be retried; Forbidden/404/
                # Conflict or SDK errors silently killed the background watch.
                self._failures += 1
                if self._is_stale_resource_version(exc):
                    # etcd compaction: resume from a fresh LIST instead of
                    # reconnecting with the same expired resourceVersion.
                    resource_version = None
                    logger.warning(
                        "job_watch_resource_version_expired", extra={"error": str(exc)}
                    )
                if isinstance(exc, UpstreamError):
                    logger.warning("job_watch_reconnect", extra={"error": str(exc)})
                else:
                    logger.exception("job_watch_failed", extra={"error": str(exc)})
                delay = min(
                    self._backoff_base_s * (2 ** (self._failures - 1)),
                    self._max_backoff_s,
                )
                self._notify("informer_watch_failure", type(exc).__name__)
                await self._sleep(delay)

    @staticmethod
    def _is_stale_resource_version(exc: Exception) -> bool:
        text = str(exc).lower()
        return (
            "410" in text
            or "resource version" in text
            or "resourceversion" in text
            or "too old" in text
            or "expired" in text
        )

    def _alert(
        self, event: Mapping[str, Any], exc: Exception, attempts: int
    ) -> None:
        if self._on_handler_error is None:
            return
        try:
            result = self._on_handler_error(event, exc, attempts)
            if asyncio.iscoroutine(result):
                asyncio.create_task(result)  # noqa: RUF006 - fire-and-forget alert
        except Exception:  # noqa: BLE001 - alerting must never break the watch
            logger.warning("job_event_alert_failed", exc_info=True)

    def _notify(self, name: str, *args: object) -> None:
        recorder = getattr(metrics, name, None)
        if recorder is not None:
            recorder(*args)

    @staticmethod
    def _next_rv(
        event: Mapping[str, Any], current: str | None
    ) -> str | None:
        metadata = event.get("object", {}).get("metadata", {})
        return metadata.get("resourceVersion", current)