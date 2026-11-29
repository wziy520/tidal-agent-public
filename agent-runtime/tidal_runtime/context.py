"""TaskContext exposed to handlers (contract 01a section 11)."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tidal_runtime.errors import DrainRequested, WatchdogTimeout
from tidal_runtime.task import TaskView

HANDLER_VERSION = "1.0.0"


class DrainSignal:
    """SIGTERM/SIGINT latch; never interrupts in-flight calls."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def request(self) -> None:
        self._event.set()

    @property
    def requested(self) -> bool:
        return self._event.is_set()


@dataclass(frozen=True)
class Usage:
    tokens: int = 0
    cpu_seconds: float = 0.0

    def add(self, tokens: int = 0, cpu_seconds: float = 0.0) -> Usage:
        return Usage(
            tokens=self.tokens + max(0, tokens),
            cpu_seconds=self.cpu_seconds + max(0.0, cpu_seconds),
        )

    def as_dict(self) -> dict[str, Any]:
        return {"tokens": self.tokens, "cpu_seconds": self.cpu_seconds}


@dataclass
class HeartbeatState:
    drain_requested: bool = False
    timed_out: bool = False
    failures: int = 0
    token_budget_remaining: int | None = None
    last_response_at: datetime | None = None


@dataclass
class TaskContext:
    task: TaskView
    llm: Any
    mcp: Any
    artifacts: Any
    checkpoints: Any
    objects: Any
    heartbeat: HeartbeatState = field(default_factory=HeartbeatState)
    drain: DrainSignal = field(default_factory=DrainSignal)
    log: logging.Logger = field(default_factory=lambda: logging.getLogger("tidal_runtime"))
    usage: Usage = field(default_factory=Usage)
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))
    sentinel_path: str | None = None
    workspace: Path = Path("/workspace")
    current_step: int = 0
    checkpoint_step: int = 0
    latest_checkpoint_uri: str | None = None
    handler_version: str = HANDLER_VERSION
    #: Optional sandbox audit sink (``HttpAuditSink`` in production).
    audit: Any = None

    def should_drain(self) -> bool:
        if self.drain.requested or self.heartbeat.drain_requested:
            return True
        return bool(self.sentinel_path and os.path.exists(self.sentinel_path))

    def checkpoint_boundary(self, step: int) -> None:
        self.current_step = step
        if self.should_drain():
            raise DrainRequested(step)
        if self.heartbeat.timed_out:
            raise WatchdogTimeout(step)

    async def checkpoint(self, step: int, blob: dict[str, Any]) -> str:
        self.current_step = step
        payload = {
            **blob,
            "handler": self.task.task_type.value,
            "handler_version": self.handler_version,
            "input_hash": self.task.input_hash,
            "usage": self.usage.as_dict(),
        }
        uri = await self.checkpoints.save(step, payload)
        self.checkpoint_step = max(self.checkpoint_step, step)
        self.latest_checkpoint_uri = uri
        return uri

    async def resume(self) -> Any:
        return await self.checkpoints.load_latest(
            expected_input_hash=self.task.input_hash,
            expected_handler=self.task.task_type.value,
            expected_handler_version=self.handler_version,
        )

    def record_usage(self, tokens: int = 0, cpu_seconds: float = 0.0) -> None:
        self.usage = self.usage.add(tokens, cpu_seconds)

    def cpu_seconds(self) -> float:
        try:
            import resource

            usage = resource.getrusage(resource.RUSAGE_SELF)
            return float(usage.ru_utime + usage.ru_stime)
        except (ImportError, OSError):  # pragma: no cover - non-POSIX
            return 0.0