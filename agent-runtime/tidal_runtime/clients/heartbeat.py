"""30-second heartbeat loop; drain flag is the redundant signal channel."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict

from tidal_runtime.context import TaskContext

logger = logging.getLogger("tidal_runtime.heartbeat")


class HeartbeatResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    drain: bool = False
    grace_remaining_s: int = 0
    token_budget_remaining: int | None = None


class HeartbeatTransport(Protocol):
    async def send(self, payload: dict[str, Any]) -> HeartbeatResponse: ...


class HttpHeartbeatTransport:
    def __init__(
        self,
        endpoint: str,
        token_provider: Callable[[], str | None],
        *,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 10.0,
    ) -> None:
        self._url = f"{endpoint.rstrip('/')}/internal/v1/heartbeat"
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def send(self, payload: dict[str, Any]) -> HeartbeatResponse:
        token = self._token_provider()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = await self._client.post(self._url, json=payload, headers=headers)
        response.raise_for_status()
        return HeartbeatResponse.model_validate(response.json())

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class HeartbeatLoop:
    def __init__(
        self,
        ctx: TaskContext,
        transport: HeartbeatTransport,
        *,
        interval_s: int = 30,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._ctx = ctx
        self._transport = transport
        self._interval_s = interval_s
        self._sleep = sleep
        self._clock = clock or (lambda: datetime.now(UTC))
        self._stopped = False

    def _payload(self) -> dict[str, Any]:
        return {
            "task_id": self._ctx.task.id,
            "step": self._ctx.current_step,
            "checkpoint_step": self._ctx.checkpoint_step,
            "checkpoint_uri": self._ctx.latest_checkpoint_uri,
            "state": "running",
            "tokens_used": self._ctx.usage.tokens,
            "cpu_seconds": self._ctx.usage.cpu_seconds,
            "ts": self._clock().isoformat(),
        }

    async def send_once(self) -> bool:
        try:
            response = await self._transport.send(self._payload())
        except Exception as exc:  # noqa: BLE001 - never fatal by design
            self._ctx.heartbeat.failures += 1
            if self._ctx.heartbeat.failures >= 5:
                logger.error(
                    "heartbeat_failures",
                    extra={"failures": self._ctx.heartbeat.failures, "error": str(exc)},
                )
            return False
        self._ctx.heartbeat.failures = 0
        self._ctx.heartbeat.drain_requested = response.drain
        self._ctx.heartbeat.timed_out = response.grace_remaining_s <= 0
        self._ctx.heartbeat.token_budget_remaining = response.token_budget_remaining
        self._ctx.heartbeat.last_response_at = self._clock()
        return True

    async def run(self, max_beats: int | None = None) -> None:
        beats = 0
        while not self._stopped:
            await self.send_once()
            beats += 1
            if max_beats is not None and beats >= max_beats:
                return
            await self._sleep(self._interval_s)

    async def __aenter__(self) -> HeartbeatLoop:
        self._task = asyncio.create_task(self.run())
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        self._stopped = True
        task = getattr(self, "_task", None)
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task