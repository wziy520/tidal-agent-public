"""Single-leader election over Redis with a monotonic fencing token (S-01).

The lock value is ``instance_id:boot_id``; ``boot_id`` changes on every
process start so a restarted process can never mistake a stale lock for its
own.  Renew and release compare the value atomically inside Lua (see
``tidal.adapters.redisx``).
"""

from __future__ import annotations

import logging
import secrets

from services.scheduler.ports import LeaderElector
from tidal.adapters.redisx import RedisFence, RedisLock

logger = logging.getLogger(__name__)

DEFAULT_LEADER_KEY = "tidal:scheduler:leader"
DEFAULT_FENCE_KEY = "tidal:scheduler:fence"
DEFAULT_LEADER_TTL_S = 15


class SchedulerLeader(LeaderElector):
    def __init__(
        self,
        redis: object,
        *,
        key: str = DEFAULT_LEADER_KEY,
        ttl_s: int = DEFAULT_LEADER_TTL_S,
        fence_key: str = DEFAULT_FENCE_KEY,
        instance_id: str | None = None,
        boot_id: str | None = None,
    ) -> None:
        self._instance_id = instance_id or "scheduler"
        self._boot_id = boot_id or secrets.token_hex(8)
        self._owner = f"{self._instance_id}:{self._boot_id}"
        self._lock = RedisLock(redis, key, ttl_s, token=self._owner)  # type: ignore[arg-type]
        self._fence_store = RedisFence(redis, fence_key)  # type: ignore[arg-type]
        self._is_leader = False
        self._fence = 0

    @property
    def owner(self) -> str:
        return self._owner

    @property
    def is_leader(self) -> bool:
        return self._is_leader

    @property
    def fence(self) -> int:
        return self._fence

    async def try_acquire(self) -> bool:
        if self._is_leader:
            return await self.renew()
        acquired = await self._lock.acquire()
        if not acquired:
            return False
        self._fence = await self._fence_store.next()
        self._is_leader = True
        logger.info(
            "became scheduler leader",
            extra={"owner": self._owner, "fence": self._fence},
        )
        return True

    async def renew(self) -> bool:
        if not self._is_leader:
            return False
        renewed = await self._lock.renew()
        if not renewed:
            self._is_leader = False
            logger.warning("lost scheduler leadership", extra={"owner": self._owner})
            return False
        return True

    async def confirm(self) -> bool:
        if not self._is_leader:
            return False
        held = await self._lock.is_held()
        if not held:
            self._is_leader = False
            logger.warning("leadership fence check failed", extra={"owner": self._owner})
        return held

    async def release(self) -> bool:
        self._is_leader = False
        return await self._lock.release()