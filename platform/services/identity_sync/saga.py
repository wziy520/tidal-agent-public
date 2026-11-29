"""Idempotent HR/IdP lifecycle saga: onboard, transfer, offboard, leave.

Every step is audited; replaying the same ``event_id`` returns the stored
result without duplicating side effects.  Offboarding disables the account,
revokes grants, calls E3 ``revoke_prefix`` for live leases/tokens, cancels
running tasks, snapshots volumes and reassigns ownership (Spec 10 §2.2.5).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from enum import Enum
from typing import Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, model_validator

from services.identity_sync.token_revoker import TokenRevoker
from tidal.errors import Conflict, NotFound, ValidationError
from tidal.org import Membership, ProjectGrant


class LifecycleEventKind(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    ONBOARD = "onboard"
    TRANSFER = "transfer"
    OFFBOARD = "offboard"
    LEAVE = "leave"


class LifecycleEvent(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str = Field(min_length=1, max_length=128)
    kind: LifecycleEventKind
    uid: str = Field(min_length=1, max_length=128)
    occurred_at: datetime
    org_unit_id: str | None = Field(default=None, max_length=128)
    title: str = Field(default="", max_length=200)
    employment_type: str = "full_time"
    project_ids: frozenset[str] = frozenset()
    grants: tuple[ProjectGrant, ...] = ()
    reason: str = Field(default="", max_length=256)

    @model_validator(mode="after")
    def _validate(self) -> LifecycleEvent:
        if (
            self.occurred_at.tzinfo is None
            or self.occurred_at.utcoffset() is None
        ):
            raise ValueError("occurred_at must be timezone-aware")
        for grant in self.grants:
            if grant.uid != self.uid:
                raise ValueError("grant uid must match the lifecycle event uid")
        return self


class SagaStatus(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    COMPLETED = "completed"
    REPLAYED = "replayed"


class SagaResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    event_id: str
    uid: str
    kind: LifecycleEventKind
    status: SagaStatus
    steps: tuple[str, ...] = ()
    leases_revoked: int = 0
    grants_revoked: int = 0


@runtime_checkable
class LifecycleDirectory(Protocol):
    async def get_membership(self, uid: str) -> Membership | None: ...

    async def save_membership(self, membership: Membership) -> None: ...

    async def list_memberships(self) -> list[Membership]: ...

    async def save_grant(self, grant: ProjectGrant) -> None: ...

    async def revoke_grants(
        self, uid: str, keep_projects: frozenset[str], actor: str
    ) -> int: ...


@runtime_checkable
class WorkloadControl(Protocol):
    async def cancel_tasks(self, uid: str, *, reason: str) -> int: ...

    async def snapshot_volumes(self, uid: str) -> str | None: ...

    async def reassign_owner(self, uid: str, *, actor: str) -> int: ...


@runtime_checkable
class AuditSink(Protocol):
    async def append(
        self,
        *,
        action: str,
        actor: str,
        target: str,
        payload: dict[str, object],
        ts: datetime,
    ) -> None: ...


class LifecycleSaga:
    def __init__(
        self,
        directory: LifecycleDirectory,
        revoker: TokenRevoker,
        workloads: WorkloadControl,
        audit: AuditSink | None = None,
        *,
        clock: object | None = None,
    ) -> None:
        self._directory = directory
        self._revoker = revoker
        self._workloads = workloads
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = asyncio.Lock()
        self._results: dict[str, SagaResult] = {}

    async def handle(self, event: LifecycleEvent) -> SagaResult:
        async with self._lock:
            previous = self._results.get(event.event_id)
            if previous is not None:
                return previous.model_copy(update={"status": SagaStatus.REPLAYED})
            result = await self._dispatch(event)
            self._results[event.event_id] = result
            return result

    async def _dispatch(self, event: LifecycleEvent) -> SagaResult:
        if event.kind is LifecycleEventKind.ONBOARD:
            return await self._onboard(event)
        if event.kind is LifecycleEventKind.TRANSFER:
            return await self._transfer(event)
        if event.kind is LifecycleEventKind.OFFBOARD:
            return await self._offboard(event)
        if event.kind is LifecycleEventKind.LEAVE:
            return await self._leave(event)
        raise ValidationError(f"unsupported lifecycle event {event.kind}")

    async def _onboard(self, event: LifecycleEvent) -> SagaResult:
        existing = await self._directory.get_membership(event.uid)
        if existing is not None and existing.status == "active" and (
            event.org_unit_id is None or existing.org_unit_id == event.org_unit_id
        ):
            steps = ("membership.existing",)
        else:
            if event.org_unit_id is None and existing is None:
                raise ValidationError("onboard requires org_unit_id for a new member")
            membership = Membership(
                uid=event.uid,
                org_unit_id=event.org_unit_id
                or (existing.org_unit_id if existing is not None else ""),
                title=event.title,
                employment_type=_employment_type(event.employment_type),
                valid_from=event.occurred_at,
                status="active",
            )
            await self._directory.save_membership(membership)
            steps = ("membership.created" if existing is None else "membership.updated",)
        for grant in event.grants:
            await self._directory.save_grant(grant)
        if event.grants:
            steps = (*steps, "grants.created")
        return await self._result(event, steps, 0, 0)

    async def _transfer(self, event: LifecycleEvent) -> SagaResult:
        existing = await self._directory.get_membership(event.uid)
        if existing is None:
            raise NotFound(f"membership not found: {event.uid}")
        if existing.status == "terminated":
            raise Conflict("cannot transfer a terminated membership")
        updated = existing.model_copy(
            update={
                "org_unit_id": event.org_unit_id or existing.org_unit_id,
                "title": event.title or existing.title,
                "employment_type": _employment_type(event.employment_type),
                "status": "active",
            }
        )
        await self._directory.save_membership(updated)
        revoked = await self._directory.revoke_grants(
            event.uid, event.project_ids, "system:identity-sync"
        )
        for grant in event.grants:
            await self._directory.save_grant(grant)
        steps = ("membership.updated", "grants.reconciled")
        if event.grants:
            steps = (*steps, "grants.created")
        return await self._result(event, steps, 0, revoked)

    async def _offboard(self, event: LifecycleEvent) -> SagaResult:
        steps: list[str] = []
        existing = await self._directory.get_membership(event.uid)
        if existing is not None and existing.status != "terminated":
            terminated = existing.with_status("terminated", now=event.occurred_at)
            await self._directory.save_membership(terminated)
            steps.append("membership.terminated")
        revoked_grants = await self._directory.revoke_grants(
            event.uid, frozenset(), "system:identity-sync"
        )
        steps.append("grants.revoked")
        revocation = await self._revoker.revoke_prefix(
            event.uid, reason=event.reason or "offboard", now=event.occurred_at
        )
        steps.append("tokens.revoked")
        await self._workloads.cancel_tasks(
            event.uid, reason=event.reason or "offboard"
        )
        steps.append("tasks.cancelled")
        snapshot = await self._workloads.snapshot_volumes(event.uid)
        steps.append("volumes.snapshotted" if snapshot else "volumes.none")
        await self._workloads.reassign_owner(event.uid, actor="system:identity-sync")
        steps.append("owner.reassigned")
        return await self._result(
            event, tuple(steps), revocation.leases_revoked, revoked_grants
        )

    async def _leave(self, event: LifecycleEvent) -> SagaResult:
        existing = await self._directory.get_membership(event.uid)
        if existing is None:
            raise NotFound(f"membership not found: {event.uid}")
        suspended = existing.with_status("suspended")
        await self._directory.save_membership(suspended)
        revocation = await self._revoker.revoke_prefix(
            event.uid, reason="leave", now=event.occurred_at
        )
        return await self._result(
            event,
            ("membership.suspended", "tokens.revoked"),
            revocation.leases_revoked,
            0,
        )

    async def reconcile_orphans(
        self,
        active_uids: frozenset[str] | set[str],
        *,
        now: datetime | None = None,
    ) -> tuple[SagaResult, ...]:
        timestamp = now or self._clock()
        results: list[SagaResult] = []
        for membership in await self._directory.list_memberships():
            if membership.uid in active_uids or membership.status == "terminated":
                continue
            event = LifecycleEvent(
                event_id=f"orphan:{membership.uid}:{timestamp.date().isoformat()}",
                kind=LifecycleEventKind.OFFBOARD,
                uid=membership.uid,
                occurred_at=timestamp,
                reason="orphan_reconcile",
            )
            results.append(await self.handle(event))
        return tuple(results)

    async def _result(
        self,
        event: LifecycleEvent,
        steps: tuple[str, ...],
        leases_revoked: int,
        grants_revoked: int,
    ) -> SagaResult:
        if self._audit is not None:
            await self._audit.append(
                action=f"identity.{event.kind.value}",
                actor="system:identity-sync",
                target=event.uid,
                payload={
                    "event_id": event.event_id,
                    "steps": list(steps),
                    "leases_revoked": leases_revoked,
                    "grants_revoked": grants_revoked,
                },
                ts=event.occurred_at,
            )
        return SagaResult(
            event_id=event.event_id,
            uid=event.uid,
            kind=event.kind,
            status=SagaStatus.COMPLETED,
            steps=steps,
            leases_revoked=leases_revoked,
            grants_revoked=grants_revoked,
        )


def _employment_type(value: str) -> str:
    if value not in {"full_time", "contractor", "intern"}:
        raise ValidationError(f"invalid employment_type: {value}")
    return value