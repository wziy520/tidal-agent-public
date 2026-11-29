"""PostgreSQL adapters for the scheduler (S-08).

The queue uses the shared two-phase ``FOR UPDATE SKIP LOCKED`` statements from
the domain adapter module.  The task store adds a CAS transition guarded by
``state`` + ``updated_at`` and then saves the fully-mutated domain task in the
same transaction.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy.exc import IntegrityError

from services.scheduler import sql
from tidal.adapters._const import DEFAULT_CLAIM_LEASE_S, GLOBAL_DEPTH_KEY
from tidal.adapters.pg_convert import queue_entry_from_mapping, task_from_mapping
from tidal.errors import Conflict, NotFound, ValidationError
from tidal.models import QueueEntry, Task, TaskEvent, UsageRecord
from tidal.quota_tree import Usage
from tidal.statemachine import TaskState

__all__ = ["PgSchedulerQueue", "PgSchedulerTaskStore"]


class PgSchedulerTaskStore:
    def __init__(self, repo: object, session_factory: object) -> None:
        self._repo = repo
        self._sessions = session_factory

    async def get(self, task_id: str) -> Task | None:
        return await self._repo.get(task_id)  # type: ignore[attr-defined]

    async def save(self, task: Task) -> None:
        await self._repo.save(task)  # type: ignore[attr-defined]

    async def list(
        self,
        tenant_id: str | None,
        state: TaskState | None,
        page: int,
        limit: int,
    ) -> tuple[list[Task], int]:
        return await self._repo.list(tenant_id, state, page, limit)  # type: ignore[attr-defined]

    async def count_running(self, tenant_id: str) -> int:
        return await self._repo.count_running(tenant_id)  # type: ignore[attr-defined]

    async def count_active(self, tenant_id: str) -> int:
        """RUNNING + ADMITTED (not yet started) tasks count against quota."""

        async with self._sessions() as session:  # type: ignore[operator]
            value = await session.scalar(
                sql.COUNT_ACTIVE_SQL, {"tenant_id": tenant_id}
            )
        return int(value or 0)

    async def count_active_by_tenant(
        self, tenant_ids: list[str] | set[str]
    ) -> dict[str, int]:
        """P2-7: batch variant of :meth:`count_active` (one round trip)."""

        ids = sorted({str(value) for value in tenant_ids})
        if not ids:
            return {}
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (
                (await session.execute(sql.COUNT_ACTIVE_BY_TENANT_SQL, {"tenant_ids": ids}))
                .mappings()
                .all()
            )
        return {str(row["tenant_id"]): int(row["active"]) for row in rows}

    async def count_running_by_tenant(
        self, tenant_ids: list[str] | set[str]
    ) -> dict[str, int]:
        """P2-7: batch variant of :meth:`count_running` (one round trip)."""

        ids = sorted({str(value) for value in tenant_ids})
        if not ids:
            return {}
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (
                (
                    await session.execute(
                        sql.COUNT_RUNNING_BY_TENANT_SQL, {"tenant_ids": ids}
                    )
                )
                .mappings()
                .all()
            )
        return {str(row["tenant_id"]): int(row["active"]) for row in rows}

    async def get_many(self, task_ids: list[str] | set[str]) -> dict[str, Task]:
        """P2-7: fetch every candidate task in one query."""

        ids = sorted({str(value) for value in task_ids})
        if not ids:
            return {}
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (
                (await session.execute(sql.TASKS_BY_IDS_SQL, {"task_ids": ids}))
                .mappings()
                .all()
            )
        return {str(row["id"]): task_from_mapping(row) for row in rows}

    async def usage_today(
        self, tenant_ids: list[str] | set[str], day_start: datetime, now: datetime
    ) -> dict[str, UsageRecord]:
        """P1-8: aggregate today's CPU/tokens per tenant in one query."""

        ids = sorted({str(value) for value in tenant_ids})
        if not ids:
            return {}
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (
                (
                    await session.execute(
                        sql.TENANT_USAGE_SQL,
                        {"tenant_ids": ids, "day_start": day_start},
                    )
                )
                .mappings()
                .all()
            )
        return {
            str(row["tenant_id"]): UsageRecord(
                tenant_id=str(row["tenant_id"]),
                task_id="",
                ts=now,
                tokens=int(row["tokens"] or 0),
                cpu_seconds=float(row["cpu_seconds"] or 0.0),
            )
            for row in rows
        }

    async def usage_by_org_unit(self, now: datetime) -> dict[str, Usage]:
        """P1-7: one grouped aggregate for every org unit in the table."""

        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (
                (
                    await session.execute(
                        sql.UNIT_USAGE_SQL, {"day_start": day_start}
                    )
                )
                .mappings()
                .all()
            )
        return {
            str(row["org_unit_id"]): Usage(
                concurrent=int(row["concurrent"] or 0),
                cpu_hours=float(row["cpu_seconds"] or 0.0) / 3600.0,
                tokens=int(row["tokens"] or 0),
            )
            for row in rows
            if row["org_unit_id"] is not None
        }

    async def list_expired(self, now: datetime, limit: int) -> list[Task]:
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (
                (
                    await session.execute(
                        sql.LIST_EXPIRED_SQL, {"now": now, "limit": limit}
                    )
                )
                .mappings()
                .all()
            )
        return [task_from_mapping(row) for row in rows]

    async def cas_transition(
        self,
        task_id: str,
        expected: TaskState,
        to: TaskState,
        now: datetime,
        *,
        reason: str = "",
        actor: str = "system:scheduler",
        lease_owner: str | None = None,
    ) -> tuple[Task, TaskEvent] | None:
        task = await self.get(task_id)
        if task is None or task.state is not expected:
            return None
        updated, event = task.transition(to, now, reason, actor=actor)
        params = {
            "task_id": task_id,
            "expected_state": expected.value,
            "to_state": to.value,
            "now": now,
            "lease_owner": lease_owner,
        }
        async with self._sessions() as session:  # type: ignore[operator]
            result = await session.execute(sql.CAS_TASK_SQL, params)
            rows = result.mappings().all() if hasattr(result, "mappings") else []
            if not rows and int(getattr(result, "rowcount", 0) or 0) == 0:
                await session.rollback()
                return None
            if rows:
                # P0-1: adopt the DB-generated timestamp verbatim so the
                # following domain upsert compares equal timestamps, never a
                # Python clock that is behind the transaction clock.
                db_now = rows[0].get("updated_at")
                if isinstance(db_now, datetime) and db_now != now:
                    updated = updated.model_copy(update={"updated_at": db_now})
                    event = event.model_copy(update={"ts": db_now})
                    now = db_now
            await self._repo.save(updated, session=session)  # type: ignore[attr-defined]
            await session.commit()
        return updated, event


class PgSchedulerQueue:
    def __init__(
        self,
        session_factory: object,
        claim_lease_s: int = DEFAULT_CLAIM_LEASE_S,
    ) -> None:
        if claim_lease_s <= 0:
            raise ValidationError("claim_lease_s must be > 0")
        self._sessions = session_factory
        self._claim_lease_s = claim_lease_s

    async def enqueue(self, entry: QueueEntry) -> None:
        params = self._entry_params(entry)
        try:
            async with self._sessions() as session:  # type: ignore[operator]
                await session.execute(sql.INSERT_QUEUE_SQL, params)
                await session.commit()
        except IntegrityError as exc:
            raise Conflict(f"task {entry.task_id} is already queued") from exc

    async def dequeue_batch(
        self,
        limit: int,
        exclude_tenants: frozenset[str],
        *,
        lease_owner: str | None = None,
    ) -> list[QueueEntry]:
        if limit <= 0:
            return []
        params = {
            "limit": limit,
            "exclude": list(exclude_tenants),
            "owner": lease_owner or f"pg:{uuid.uuid4().hex}",
            "lease": float(self._claim_lease_s),
        }
        async with self._sessions() as session:  # type: ignore[operator]
            heads = (await session.execute(sql.DEQUEUE_HEADS_SQL, params)).mappings().all()
            rows = list(heads)
            remaining = limit - len(rows)
            if remaining > 0:
                fill = (
                    (
                        await session.execute(
                            sql.DEQUEUE_FILL_SQL, {**params, "limit": remaining}
                        )
                    )
                    .mappings()
                    .all()
                )
                rows.extend(fill)
            # The claim (CLAIMED + lease) is the durable hand-off between
            # scheduler replicas; without an explicit commit it would roll
            # back on session close and the same rows would be claimed twice.
            await session.commit()
        return [queue_entry_from_mapping(row) for row in rows]

    async def position(self, task_id: str) -> int:
        async with self._sessions() as session:  # type: ignore[operator]
            value = await session.scalar(sql.POSITION_SQL, {"task_id": task_id})
        return int(value or 0)

    async def requeue(
        self, entry: QueueEntry, *, lease_owner: str | None = None
    ) -> None:
        params = {**self._entry_params(entry), "lease_owner": lease_owner}
        async with self._sessions() as session:  # type: ignore[operator]
            result = await session.execute(sql.REQUEUE_ENTRY_SQL, params)
            if int(result.rowcount or 0) == 0:
                await session.rollback()
                raise NotFound(f"queue entry not found: {entry.task_id}")
            await session.commit()

    async def requeue_task(
        self,
        task_id: str,
        *,
        run_after: datetime | None = None,
        lease_owner: str | None = None,
    ) -> bool:
        async with self._sessions() as session:  # type: ignore[operator]
            result = await session.execute(
                sql.REQUEUE_TASK_SQL,
                {
                    "task_id": task_id,
                    "run_after": run_after,
                    "lease_owner": lease_owner,
                },
            )
            await session.commit()
        return int(result.rowcount or 0) > 0

    async def complete(
        self, task_id: str, *, lease_owner: str | None = None
    ) -> None:
        async with self._sessions() as session:  # type: ignore[operator]
            await session.execute(
                sql.MARK_ADMITTED_SQL,
                {"task_id": task_id, "lease_owner": lease_owner},
            )
            await session.commit()

    async def depth(self) -> dict[str, int]:
        async with self._sessions() as session:  # type: ignore[operator]
            rows = (await session.execute(sql.DEPTH_SQL)).all()
        result = {GLOBAL_DEPTH_KEY: 0}
        for tenant_id, count in rows:
            if tenant_id is None:
                result[GLOBAL_DEPTH_KEY] = int(count)
            else:
                result[str(tenant_id)] = int(count)
        return result

    async def reclaim_expired(self) -> int:
        async with self._sessions() as session:  # type: ignore[operator]
            result = await session.execute(sql.RECLAIM_SQL)
            await session.commit()
        return int(result.rowcount or 0)

    @staticmethod
    def _entry_params(entry: QueueEntry) -> dict[str, Any]:
        return {
            "task_id": entry.task_id,
            "tenant_id": entry.tenant_id,
            "priority": entry.priority,
            "deadline": entry.deadline,
            "enqueue_seq": entry.enqueue_seq,
            "queued_at": entry.queued_at,
            "run_after": entry.run_after,
            "est_cpu": entry.est_cpu,
            "est_mem_gb": entry.est_mem_gb,
        }