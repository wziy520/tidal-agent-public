"""PostgreSQL-backed scheduling policy + live-volume snapshot stores (E7a).

Both tables are created by Alembic revision ``0010_scheduling_policy``.  The
policy row is version-fenced: a save whose version is not greater than the
stored version is rejected so two admins cannot silently overwrite each other.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import text

from tidal.errors import Conflict, ValidationError
from tidal.scheduling_policy import SchedulingPolicy, default_policy

LOAD_SQL = text(
    "SELECT id, version, updated_by, updated_at, payload "
    "FROM scheduling_policies WHERE id = :id"
)
UPSERT_SQL = text(
    "INSERT INTO scheduling_policies "
    "(id, version, updated_by, updated_at, payload) "
    "VALUES (:id, :version, :updated_by, :updated_at, CAST(:payload AS jsonb)) "
    "ON CONFLICT (id) DO UPDATE SET "
    "version = EXCLUDED.version, updated_by = EXCLUDED.updated_by, "
    "updated_at = EXCLUDED.updated_at, payload = EXCLUDED.payload "
    "WHERE scheduling_policies.version < EXCLUDED.version"
)
VERSION_SQL = text("SELECT version FROM scheduling_policies WHERE id = :id")

LIVE_LOAD_SQL = text("SELECT payload FROM scheduling_live WHERE id = :id")
LIVE_UPSERT_SQL = text(
    "INSERT INTO scheduling_live (id, payload, updated_at) "
    "VALUES (:id, CAST(:payload AS jsonb), now()) "
    "ON CONFLICT (id) DO UPDATE SET payload = EXCLUDED.payload, updated_at = now()"
)


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes, bytearray)):
        decoded = json.loads(value)
        if isinstance(decoded, dict):
            return decoded
    raise ValidationError("stored scheduling policy payload is not a mapping")


class PgPolicyStore:
    def __init__(self, session_factory: object, *, policy_id: str = "default") -> None:
        self._sessions = session_factory
        self._policy_id = policy_id

    async def load(self) -> SchedulingPolicy | None:
        async with self._sessions() as session:  # type: ignore[operator]
            row = (
                (await session.execute(LOAD_SQL, {"id": self._policy_id}))
                .mappings()
                .first()
            )
        if row is None:
            # P2-10: no saved override means the built-in P0/P1/P2 policy is
            # in force, never "policy disabled".
            return default_policy()
        payload = _as_mapping(row["payload"])
        payload.update(
            {
                "id": row["id"],
                "version": int(row["version"]),
                "updated_by": row["updated_by"],
                "updated_at": row["updated_at"],
            }
        )
        return SchedulingPolicy.model_validate(payload)

    async def save(self, policy: SchedulingPolicy) -> None:
        if policy.id != self._policy_id:
            raise ValidationError(
                f"policy id {policy.id!r} does not match store id {self._policy_id!r}"
            )
        payload = json.dumps(policy.model_dump(mode="json"), sort_keys=True)
        async with self._sessions() as session:  # type: ignore[operator]
            result = await session.execute(
                UPSERT_SQL,
                {
                    "id": policy.id,
                    "version": policy.version,
                    "updated_by": policy.updated_by,
                    "updated_at": policy.updated_at,
                    "payload": payload,
                },
            )
            if int(result.rowcount or 0) == 0:
                await session.rollback()
                raise Conflict(
                    f"stale scheduling policy version {policy.version}"
                )
            await session.commit()

    async def version(self) -> int:
        async with self._sessions() as session:  # type: ignore[operator]
            value = await session.scalar(VERSION_SQL, {"id": self._policy_id})
        return int(value or 0)


class PgLiveStore:
    """Single-row snapshot published by the scheduler every cycle."""

    def __init__(self, session_factory: object, *, key: str = "default") -> None:
        self._sessions = session_factory
        self._key = key

    async def read(self) -> dict[str, Any] | None:
        async with self._sessions() as session:  # type: ignore[operator]
            value = await session.scalar(LIVE_LOAD_SQL, {"id": self._key})
        if value is None:
            return None
        return _as_mapping(value)

    async def write(self, payload: dict[str, Any]) -> None:
        if not isinstance(payload, dict):
            raise ValidationError("live snapshot must be a mapping")
        async with self._sessions() as session:  # type: ignore[operator]
            await session.execute(
                LIVE_UPSERT_SQL,
                {"id": self._key, "payload": json.dumps(payload, sort_keys=True)},
            )
            await session.commit()