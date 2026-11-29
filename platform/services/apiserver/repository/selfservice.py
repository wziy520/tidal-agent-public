"""In-memory stores for PATs and user MCP connector configuration."""

from __future__ import annotations

import asyncio
from datetime import datetime

from tidal.errors import Conflict, NotFound
from tidal.selfservice import PersonalAccessToken, UserConnectorConfig


class MemoryPatStore:
    """Dictionary-backed PAT store; hashes are unique per token."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: dict[str, PersonalAccessToken] = {}

    async def create(self, record: PersonalAccessToken) -> None:
        async with self._lock:
            if record.id in self._records:
                raise Conflict("personal access token already exists")
            if any(
                existing.token_hash == record.token_hash
                for existing in self._records.values()
            ):
                raise Conflict("token hash already exists")
            self._records[record.id] = record

    async def get(self, pat_id: str) -> PersonalAccessToken | None:
        async with self._lock:
            return self._records.get(pat_id)

    async def get_by_hash(self, token_hash: str) -> PersonalAccessToken | None:
        async with self._lock:
            for record in self._records.values():
                if record.token_hash == token_hash:
                    return record
            return None

    async def list_by_owner(self, owner_uid: str) -> list[PersonalAccessToken]:
        async with self._lock:
            return sorted(
                (r for r in self._records.values() if r.owner_uid == owner_uid),
                key=lambda r: (-r.created_at.timestamp(), r.id),
            )

    async def save(self, record: PersonalAccessToken) -> None:
        async with self._lock:
            if record.id not in self._records:
                raise NotFound("personal access token not found")
            self._records[record.id] = record

    async def revoke(
        self, pat_id: str, *, owner_uid: str | None, now: datetime
    ) -> PersonalAccessToken | None:
        async with self._lock:
            record = self._records.get(pat_id)
            if record is None or (
                owner_uid is not None and record.owner_uid != owner_uid
            ):
                return None
            updated = record.revoked_now(now)
            self._records[pat_id] = updated
            return updated

    async def revoke_prefix(
        self, owner_uid: str, *, reason: str, now: datetime
    ) -> int:
        del reason  # the caller records the reason in the audit chain
        async with self._lock:
            revoked = 0
            for pat_id, record in list(self._records.items()):
                if record.owner_uid != owner_uid or record.revoked:
                    continue
                self._records[pat_id] = record.revoked_now(now)
                revoked += 1
            return revoked


class MemoryMcpConfigStore:
    """Dictionary-backed user connector config store keyed by id."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._records: dict[str, UserConnectorConfig] = {}

    async def save(self, config: UserConnectorConfig) -> None:
        async with self._lock:
            for existing in self._records.values():
                if (
                    existing.id != config.id
                    and existing.owner_uid == config.owner_uid
                    and existing.connector_id == config.connector_id
                ):
                    raise Conflict(
                        f"connector {config.connector_id!r} is already configured"
                    )
            self._records[config.id] = config

    async def get(self, config_id: str) -> UserConnectorConfig | None:
        async with self._lock:
            return self._records.get(config_id)

    async def get_by_connector(
        self, owner_uid: str, connector_id: str
    ) -> UserConnectorConfig | None:
        async with self._lock:
            for record in self._records.values():
                if record.owner_uid == owner_uid and record.connector_id == connector_id:
                    return record
            return None

    async def list_by_owner(self, owner_uid: str) -> list[UserConnectorConfig]:
        async with self._lock:
            return sorted(
                (r for r in self._records.values() if r.owner_uid == owner_uid),
                key=lambda r: (-r.created_at.timestamp(), r.id),
            )

    async def delete(self, config_id: str) -> None:
        async with self._lock:
            self._records.pop(config_id, None)