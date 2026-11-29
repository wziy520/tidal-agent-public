"""Scheduling policy and live-volume stores (E7a).

The scheduler hot-loads :class:`SchedulingPolicy` from PG each cycle and
publishes a live snapshot; the apiserver edits/reads the same stores.  Memory
implementations keep unit/e2e tests deterministic; the PG adapter lives in
``services.scheduler.adapters.pg_policy``.
"""

from __future__ import annotations

import asyncio
from typing import Any, Protocol, runtime_checkable

from tidal.errors import Conflict, ValidationError
from tidal.scheduling_policy import SchedulingPolicy


@runtime_checkable
class PolicyStore(Protocol):
    async def load(self) -> SchedulingPolicy | None: ...

    async def save(self, policy: SchedulingPolicy) -> None: ...

    async def version(self) -> int: ...


@runtime_checkable
class LiveStore(Protocol):
    async def read(self) -> dict[str, Any] | None: ...

    async def write(self, payload: dict[str, Any]) -> None: ...


class MemoryPolicyStore:
    """In-process policy store with monotonic-version enforcement."""

    def __init__(self, policy: SchedulingPolicy | None = None) -> None:
        self._lock = asyncio.Lock()
        self._policy = policy

    async def load(self) -> SchedulingPolicy | None:
        async with self._lock:
            return self._policy

    async def save(self, policy: SchedulingPolicy) -> None:
        async with self._lock:
            if self._policy is not None and policy.version <= self._policy.version:
                raise Conflict(
                    f"stale scheduling policy version {policy.version} "
                    f"(current {self._policy.version})"
                )
            self._policy = policy

    async def version(self) -> int:
        async with self._lock:
            return 0 if self._policy is None else self._policy.version


class MemoryLiveStore:
    """In-process snapshot store shared by the scheduler loop and tests."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._payload: dict[str, Any] | None = None

    async def read(self) -> dict[str, Any] | None:
        async with self._lock:
            return None if self._payload is None else dict(self._payload)

    async def write(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            raise ValidationError("live snapshot must be a mapping")
        async with self._lock:
            self._payload = dict(payload)