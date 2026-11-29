"""Leader fencing for batch dispatch (spec 01 §3.2).

A scheduler cycle may launch up to ``batch_max`` (500) tasks serially, which
easily outlives the 15s leader lease.  The guard renews the lease every N
launches and returns ``False`` as soon as leadership is lost, so a deposed
leader stops dispatching immediately instead of double-writing.

The fence token is also attached to every task/queue write as ``lease_owner``;
the PG adapters compare it in the write predicate (CAS), rejecting writes from
a superseded leader whose lease has expired.
"""

from __future__ import annotations

import time
from collections.abc import Callable

from services.scheduler.ports import LeaderElector

DEFAULT_RENEW_EVERY_LAUNCHES = 25
DEFAULT_RENEW_INTERVAL_S = 5.0
LOCAL_OWNER = "local"


class FenceGuard:
    """Renews leadership inside a dispatch batch and exposes the fence token."""

    def __init__(
        self,
        leader: LeaderElector | None,
        *,
        renew_every: int = DEFAULT_RENEW_EVERY_LAUNCHES,
        renew_interval_s: float = DEFAULT_RENEW_INTERVAL_S,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._leader = leader
        self._renew_every = max(1, renew_every)
        self._renew_interval_s = max(0.0, renew_interval_s)
        self._monotonic = monotonic
        self._launches = 0
        self._last_renew = monotonic()

    @property
    def token(self) -> str:
        if self._leader is None:
            return LOCAL_OWNER
        owner = getattr(self._leader, "owner", "scheduler")
        return f"{owner}:{self._leader.fence}"

    @property
    def held(self) -> bool:
        return self._leader is None or self._leader.is_leader

    async def before_launch(self) -> bool:
        """Renew if due; return ``False`` when the lease is no longer held."""

        if self._leader is None:
            return True
        if not self._leader.is_leader:
            return False
        self._launches += 1
        elapsed = self._monotonic() - self._last_renew
        if self._launches % self._renew_every == 0 or elapsed >= self._renew_interval_s:
            if not await self._leader.renew():
                return False
            self._last_renew = self._monotonic()
        return True

    async def confirm(self) -> bool:
        if self._leader is None:
            return True
        return await self._leader.confirm()