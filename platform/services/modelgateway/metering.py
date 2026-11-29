"""Usage extraction, estimation and resilient metering.

Metering must never fail a user request: repository errors are retried and
then buffered in a bounded in-process queue for background replay.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from tidal.models import UsageRecord

MAX_QUEUE = 10_000
DEFAULT_ATTEMPTS = 3


@dataclass(frozen=True)
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_tokens: int = 0
    estimated: bool = False

    def as_openai(self) -> dict[str, Any]:
        return {
            "usage": {
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "total_tokens": self.total_tokens,
                "prompt_tokens_details": {"cached_tokens": self.cached_tokens},
            }
        }


def estimate_tokens(text: str, chars_per_token: int = 4) -> int:
    if not text:
        return 0
    return max(1, math.ceil(len(text) / chars_per_token))


def _as_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def usage_from_payload(payload: dict[str, Any]) -> Usage | None:
    raw = payload.get("usage")
    if not isinstance(raw, dict):
        return None
    prompt = _as_int(raw.get("prompt_tokens"))
    completion = _as_int(raw.get("completion_tokens"))
    if prompt is None or completion is None:
        return None
    total = _as_int(raw.get("total_tokens")) or (prompt + completion)
    details = raw.get("prompt_tokens_details")
    cached = 0
    if isinstance(details, dict):
        cached = _as_int(details.get("cached_tokens")) or 0
    return Usage(
        prompt_tokens=prompt,
        completion_tokens=completion,
        total_tokens=total,
        cached_tokens=cached,
        estimated=False,
    )


class StreamUsageCollector:
    """Side-channel SSE parser used only for metering; never alters the stream."""

    def __init__(self, prompt_text: str, chars_per_token: int = 4) -> None:
        self._prompt_text = prompt_text
        self._chars_per_token = chars_per_token
        self._buffer = ""
        self._output_parts: list[str] = []
        self._usage: Usage | None = None
        self.parse_errors = 0
        self.done = False

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk.decode("utf-8", errors="replace")
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._handle_line(line.rstrip("\r"))

    def _handle_line(self, line: str) -> None:
        if not line.startswith("data:"):
            return
        data = line[len("data:") :].strip()
        if not data:
            return
        if data == "[DONE]":
            self.done = True
            return
        try:
            event = json.loads(data)
        except json.JSONDecodeError:
            self.parse_errors += 1
            return
        if not isinstance(event, dict):
            self.parse_errors += 1
            return
        usage = usage_from_payload(event)
        if usage is not None:
            self._usage = usage
        self._collect_content(event)

    def _collect_content(self, event: dict[str, Any]) -> None:
        choices = event.get("choices")
        if not isinstance(choices, list) or not choices:
            return
        choice = choices[0]
        if not isinstance(choice, dict):
            return
        delta = choice.get("delta")
        if isinstance(delta, dict) and isinstance(delta.get("content"), str):
            self._output_parts.append(delta["content"])

    def finish(self) -> Usage:
        if self._usage is not None and not self._usage.estimated:
            return self._usage
        prompt = estimate_tokens(self._prompt_text, self._chars_per_token)
        completion = estimate_tokens("".join(self._output_parts), self._chars_per_token)
        return Usage(
            prompt_tokens=prompt,
            completion_tokens=completion,
            total_tokens=prompt + completion,
            estimated=True,
        )


@dataclass
class UsageMeter:
    repo: Any
    max_queue: int = MAX_QUEUE
    attempts: int = DEFAULT_ATTEMPTS
    sleep: Any = asyncio.sleep
    clock: Any = field(default=lambda: datetime.now(UTC))
    _queue: deque[UsageRecord] = field(default_factory=deque, init=False)

    def __post_init__(self) -> None:
        self._queue = deque(maxlen=self.max_queue)

    @property
    def pending(self) -> int:
        return len(self._queue)

    async def record(self, usage: Usage, principal: Any) -> bool:
        record = UsageRecord(
            tenant_id=principal.tenant_id,
            task_id=getattr(principal, "task_id", None) or "untracked",
            ts=self.clock(),
            tokens=usage.total_tokens,
            tokens_in=usage.prompt_tokens,
            tokens_out=usage.completion_tokens,
            cpu_seconds=0.0,
        )
        for attempt in range(self.attempts):
            try:
                await self.repo.record(record)
                return True
            except Exception:  # noqa: BLE001 - metering must never break chat
                if attempt < self.attempts - 1:
                    await self.sleep(0.05 * (2**attempt))
        self._queue.append(record)
        return False

    async def flush(self) -> int:
        """Replay buffered records; returns how many succeeded."""

        replayed = 0
        remaining: deque[UsageRecord] = deque(maxlen=self.max_queue)
        while self._queue:
            record = self._queue.popleft()
            try:
                await self.repo.record(record)
                replayed += 1
            except Exception:  # noqa: BLE001 - keep for the next replay
                remaining.append(record)
        self._queue = remaining
        return replayed


def prompt_text_from_payload(payload: dict[str, Any]) -> str:
    """Stable text used for prompt-token estimation."""

    try:
        return json.dumps(payload.get("messages", []), sort_keys=True, ensure_ascii=False)
    except (TypeError, ValueError):  # pragma: no cover - unserialisable input
        return str(payload.get("messages", ""))