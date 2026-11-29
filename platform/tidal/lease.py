"""Credential leases, renewal, batch revocation and sensitive-use approvals.

The module is pure orchestration: repositories, the vault, the ABAC policy
client and the audit sink are injected.  ``LeaseService`` revalidates owner,
task window, credential status and policy before every renewal; any failed
revalidation revokes the lease and raises ``ForbiddenError`` (fail-closed).

Lease semantics follow Vault dynamic secrets: issue with a bounded TTL, renew
at the half-life while the task is alive, revoke on task end / abnormal use /
offboarding, and expire when the TTL elapses.  ``revoke_prefix`` implements the
offboarding bulk-revoke path called by the identity saga.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tidal.adapters.vault_crypto import TaskWindow, append_audit, scope_is_subset
from tidal.distribution import Credential
from tidal.errors import Conflict, ForbiddenError, NotFound, ValidationError
from tidal.models import require_aware
from tidal.org import PrincipalAttributes
from tidal.ports import AuditRepo

SubjectResolver = Callable[[str, datetime], Awaitable[PrincipalAttributes]]

DEFAULT_MAX_RENEWS = 3
DEFAULT_RENEW_THRESHOLD = 0.5
DEFAULT_MAX_LEASE_TTL_S = 86_400
DEFAULT_APPROVAL_TTL_S = 900
DEFAULT_APPROVER_ROLES = frozenset({"tenant-admin"})


class LeaseStatus(StrEnum):
    ACTIVE = "active"
    RENEWED = "renewed"
    REVOKED = "revoked"
    EXPIRED = "expired"


class ApprovalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXPIRED = "expired"


_ACTIVE_STATUSES = frozenset({LeaseStatus.ACTIVE, LeaseStatus.RENEWED})


def _aware(value: datetime | None, field: str) -> datetime:
    if value is None:
        raise ValidationError(f"{field} is required")
    return require_aware(value, field)


class CredentialLease(BaseModel):
    """One issued credential lease.  Immutable; transitions return new copies."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    lease_id: str = Field(min_length=1)
    credential_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    host: str | None = None
    scope: dict[str, Any] = Field(default_factory=dict)
    issued_at: datetime
    expires_at: datetime
    ttl_s: int = Field(gt=0)
    renew_count: int = Field(default=0, ge=0)
    max_renews: int = Field(default=DEFAULT_MAX_RENEWS, ge=0)
    status: LeaseStatus = LeaseStatus.ACTIVE
    revoked_at: datetime | None = None
    expired_at: datetime | None = None
    revoke_reason: str | None = None
    approval_ids: tuple[str, ...] = ()

    @property
    def is_terminal(self) -> bool:
        return self.status in {LeaseStatus.REVOKED, LeaseStatus.EXPIRED}

    def is_active(self, now: datetime) -> bool:
        return self.status in _ACTIVE_STATUSES and now < self.expires_at

    def needs_renewal(self, now: datetime, threshold: float = DEFAULT_RENEW_THRESHOLD) -> bool:
        if not self.is_active(now):
            return False
        remaining = (self.expires_at - now).total_seconds()
        return remaining <= self.ttl_s * threshold

    def renewed(self, now: datetime, ttl_s: int) -> CredentialLease:
        now = _aware(now, "now")
        if self.status is LeaseStatus.REVOKED:
            raise ValidationError("cannot renew a revoked lease")
        if self.status is LeaseStatus.EXPIRED or now >= self.expires_at:
            raise ValidationError("cannot renew an expired lease")
        if self.renew_count >= self.max_renews:
            raise ValidationError("lease renewal limit reached")
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s <= 0:
            raise ValidationError("lease ttl_s must be a positive integer")
        return self.model_copy(
            update={
                "ttl_s": ttl_s,
                "expires_at": now + timedelta(seconds=ttl_s),
                "renew_count": self.renew_count + 1,
                "status": LeaseStatus.RENEWED,
            }
        )

    def revoked(self, now: datetime, reason: str) -> CredentialLease:
        if self.status is LeaseStatus.REVOKED:
            return self
        if not isinstance(reason, str) or not reason:
            raise ValidationError("revoke reason must not be empty")
        return self.model_copy(
            update={
                "status": LeaseStatus.REVOKED,
                "revoked_at": _aware(now, "now"),
                "revoke_reason": reason,
            }
        )

    def expired(self, now: datetime) -> CredentialLease:
        if self.is_terminal:
            return self
        return self.model_copy(
            update={"status": LeaseStatus.EXPIRED, "expired_at": _aware(now, "now")}
        )


class SensitiveCredentialPolicy(BaseModel):
    """Independent policy row keyed by credential id (no Distribution changes)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credential_id: str = Field(min_length=1)
    requires_approval: bool = False
    approver_roles: frozenset[str] = DEFAULT_APPROVER_ROLES
    dual_approval: bool = False
    max_ttl_s: int = Field(default=3600, gt=0, le=86_400)

    @field_validator("approver_roles")
    @classmethod
    def _roles_not_empty(cls, value: frozenset[str]) -> frozenset[str]:
        if not value or any(not role for role in value):
            raise ValueError("approver_roles must be non-empty")
        return value


class ApprovalActor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    uid: str = Field(min_length=1)
    role: str = Field(min_length=1)
    approved_at: datetime


class CredentialApproval(BaseModel):
    """An approval request scoped to one credential + task + owner."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    approval_id: str = Field(min_length=1)
    credential_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    requested_ttl_s: int = Field(gt=0)
    status: ApprovalStatus = ApprovalStatus.PENDING
    created_at: datetime
    expires_at: datetime
    approvals: tuple[ApprovalActor, ...] = ()
    decided_at: datetime | None = None
    consumed_by_lease_id: str | None = None

    def is_satisfied(self, now: datetime, *, dual: bool) -> bool:
        if self.status is not ApprovalStatus.APPROVED or now >= self.expires_at:
            return False
        return not (dual and len({actor.uid for actor in self.approvals}) < 2)


class CredentialUseRequest(BaseModel):
    """Minimal decision input sent to the E1 policy client (PEP-3)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credential_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    host: str | None = None
    scope: dict[str, Any] = Field(default_factory=dict)
    subject: Any | None = None
    requested_at: datetime | None = None


class CredentialPolicyClient(Protocol):
    async def decide_credential_use(self, request: CredentialUseRequest) -> object: ...


class RevocationListLike(Protocol):
    async def revoke_prefix_marker(self, prefix: str) -> None: ...

    async def is_prefix_revoked(self, prefix: str) -> bool: ...


class LeaseMetrics(Protocol):
    def record(self, event: str, outcome: str) -> None: ...


class NullLeaseMetrics:
    def record(self, event: str, outcome: str) -> None:  # noqa: ARG002
        return None


def decision_allowed(result: object) -> bool:
    """Accept bool, ``Decision(allowed=...)`` or a mapping from the policy client."""

    if isinstance(result, bool):
        return result
    allowed = getattr(result, "allowed", None)
    if isinstance(allowed, bool):
        return allowed
    if isinstance(result, Mapping):
        return result.get("allowed") is True
    return False


def build_credential_decision_request(request: CredentialUseRequest):
    """Adapt to the stable ``services/policy/client.py`` ``decide(req)`` shape."""

    from tidal.authz import (
        ActionAttributes,
        ContextAttributes,
        DecisionRequest,
        Operations,
        ResourceAttributes,
    )
    from tidal.org import PrincipalAttributes

    subject = request.subject
    if subject is None:
        subject = PrincipalAttributes(uid=request.owner_uid)
    return DecisionRequest(
        operation=Operations.CREDENTIAL_USE,
        subject=subject,
        resource=ResourceAttributes(kind="credential", need_to_know=False),
        action=ActionAttributes(
            operation=Operations.CREDENTIAL_USE,
            destination=request.host,
            write=False,
        ),
        context=ContextAttributes(
            window_open=True,
            request_ts=request.requested_at or datetime.now(UTC),
        ),
    )


async def decide_credential_use(
    client: CredentialPolicyClient, request: CredentialUseRequest
) -> object:
    """Call the E1 client whether it exposes the convenience or ``decide`` API."""

    direct = getattr(client, "decide_credential_use", None)
    if direct is not None:
        return await direct(request)
    decide = getattr(client, "decide", None)
    if decide is None:
        raise ValidationError("policy client exposes no credential decision")
    subject = request.subject
    if subject is None:
        from tidal.org import PrincipalAttributes

        subject = PrincipalAttributes(uid=request.owner_uid)
    try:
        from services.policy.peps import decide_credential_use as pep3_decide
    except ImportError:  # pragma: no cover - E1 policy service absent
        return await decide(build_credential_decision_request(request))
    return await pep3_decide(
        client,
        subject=subject,
        tool=request.host,
        now=request.requested_at,
    )


class LeaseRepo(Protocol):
    async def create(self, lease: CredentialLease) -> None: ...

    async def get(self, lease_id: str) -> CredentialLease | None: ...

    async def by_task(self, task_id: str) -> list[CredentialLease]: ...

    async def by_owner(
        self, owner_uid: str, active_only: bool = True
    ) -> list[CredentialLease]: ...

    async def by_credential(self, credential_id: str) -> list[CredentialLease]: ...

    async def revoke_by_credential(
        self, credential_id: str, *, reason: str, now: datetime
    ) -> int: ...

    async def save(self, lease: CredentialLease) -> None: ...

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        now: datetime,
    ) -> int: ...

    async def sweep_expired(self, now: datetime) -> int: ...


class SensitivePolicyRepo(Protocol):
    async def get(self, credential_id: str) -> SensitiveCredentialPolicy | None: ...

    async def save(self, policy: SensitiveCredentialPolicy) -> None: ...


class ApprovalRepo(Protocol):
    async def create(self, approval: CredentialApproval) -> None: ...

    async def get(self, approval_id: str) -> CredentialApproval | None: ...

    async def by_task(self, task_id: str) -> list[CredentialApproval]: ...

    async def save(self, approval: CredentialApproval) -> None: ...

    async def sweep_expired(self, now: datetime) -> int: ...


class ApprovalService:
    """Sensitive-credential approval flow (request, approve, reject, expire)."""

    def __init__(
        self,
        policies: SensitivePolicyRepo,
        approvals: ApprovalRepo,
        *,
        audit: AuditRepo | None = None,
        clock: Callable[[], datetime] | None = None,
        approval_ttl_s: int = DEFAULT_APPROVAL_TTL_S,
        metrics: LeaseMetrics | None = None,
    ) -> None:
        if isinstance(approval_ttl_s, bool) or not isinstance(approval_ttl_s, int):
            raise ValidationError("approval_ttl_s must be a positive integer")
        if approval_ttl_s <= 0:
            raise ValidationError("approval_ttl_s must be a positive integer")
        self.policies = policies
        self.repo = approvals
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._ttl = approval_ttl_s
        self._metrics = metrics or NullLeaseMetrics()

    def _now(self, now: datetime | None) -> datetime:
        return require_aware(now if now is not None else self._clock())

    async def policy_for(self, credential_id: str) -> SensitiveCredentialPolicy | None:
        return await self.policies.get(credential_id)

    async def request(
        self,
        credential_id: str,
        *,
        task_id: str,
        owner_uid: str,
        reason: str,
        ttl_s: int,
        now: datetime | None = None,
    ) -> CredentialApproval | None:
        policy = await self.policies.get(credential_id)
        if policy is None or not policy.requires_approval:
            return None
        if not isinstance(reason, str) or not reason.strip():
            raise ValidationError("approval reason must not be empty")
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s <= 0:
            raise ValidationError("approval ttl_s must be a positive integer")
        if ttl_s > policy.max_ttl_s:
            raise ValidationError("requested ttl exceeds the sensitive-credential policy")
        current = self._now(now)
        approval = CredentialApproval(
            approval_id=uuid.uuid4().hex,
            credential_id=credential_id,
            task_id=task_id,
            owner_uid=owner_uid,
            reason=reason.strip(),
            requested_ttl_s=ttl_s,
            created_at=current,
            expires_at=current + timedelta(seconds=self._ttl),
        )
        await self.repo.create(approval)
        await append_audit(
            self._audit,
            "credential.approval_requested",
            owner_uid,
            {
                "approval_id": approval.approval_id,
                "credential_id": credential_id,
                "task_id": task_id,
                "requested_ttl_s": ttl_s,
            },
            now=current,
        )
        self._metrics.record("approval", "requested")
        return approval

    async def _policy_or_deny(self, credential_id: str) -> SensitiveCredentialPolicy:
        policy = await self.policies.get(credential_id)
        if policy is None:
            raise ForbiddenError("sensitive policy is not configured", code="approval_required")
        return policy

    async def approve(
        self,
        approval_id: str,
        *,
        actor_uid: str,
        roles: frozenset[str] | set[str],
        now: datetime | None = None,
    ) -> CredentialApproval:
        approval = await self._pending(approval_id, now)
        policy = await self._policy_or_deny(approval.credential_id)
        role = next((item for item in sorted(roles) if item in policy.approver_roles), None)
        if role is None:
            raise ForbiddenError("actor role cannot approve this credential")
        if actor_uid == approval.owner_uid:
            raise ForbiddenError("requesters cannot approve their own credential")
        if any(actor.uid == actor_uid for actor in approval.approvals):
            raise ForbiddenError("actor already approved this request")
        current = self._now(now)
        updated = approval.model_copy(
            update={
                "approvals": (
                    *approval.approvals,
                    ApprovalActor(uid=actor_uid, role=role, approved_at=current),
                ),
            }
        )
        if policy.dual_approval and len(updated.approvals) < 2:
            await self.repo.save(updated)
            self._metrics.record("approval", "pending")
            return updated
        updated = updated.model_copy(
            update={"status": ApprovalStatus.APPROVED, "decided_at": current}
        )
        await self.repo.save(updated)
        await append_audit(
            self._audit,
            "credential.approval_granted",
            actor_uid,
            {
                "approval_id": approval_id,
                "credential_id": approval.credential_id,
                "task_id": approval.task_id,
                "approvers": [actor.uid for actor in updated.approvals],
            },
            now=current,
        )
        self._metrics.record("approval", "granted")
        return updated

    async def reject(
        self,
        approval_id: str,
        *,
        actor_uid: str,
        roles: frozenset[str] | set[str],
        now: datetime | None = None,
    ) -> CredentialApproval:
        approval = await self._pending(approval_id, now)
        policy = await self._policy_or_deny(approval.credential_id)
        if not any(role in policy.approver_roles for role in roles):
            raise ForbiddenError("actor role cannot reject this credential")
        current = self._now(now)
        updated = approval.model_copy(
            update={"status": ApprovalStatus.REJECTED, "decided_at": current}
        )
        await self.repo.save(updated)
        await append_audit(
            self._audit,
            "credential.approval_rejected",
            actor_uid,
            {"approval_id": approval_id, "credential_id": approval.credential_id},
            now=current,
        )
        self._metrics.record("approval", "rejected")
        return updated

    async def _pending(
        self, approval_id: str, now: datetime | None
    ) -> CredentialApproval:
        approval = await self.repo.get(approval_id)
        if approval is None:
            raise NotFound("approval request not found")
        current = self._now(now)
        if approval.status is not ApprovalStatus.PENDING:
            raise ValidationError("approval request is not pending")
        if current >= approval.expires_at:
            await self.repo.save(
                approval.model_copy(
                    update={"status": ApprovalStatus.EXPIRED, "decided_at": current}
                )
            )
            await append_audit(
                self._audit,
                "credential.approval_expired",
                "system:approval",
                {"approval_id": approval_id},
                now=current,
            )
            raise ForbiddenError("approval request expired", code="approval_required")
        return approval

    async def require(
        self,
        credential_id: str,
        *,
        task_id: str,
        owner_uid: str,
        ttl_s: int,
        now: datetime | None = None,
    ) -> CredentialApproval | None:
        policy = await self.policies.get(credential_id)
        if policy is None or not policy.requires_approval:
            return None
        if ttl_s > policy.max_ttl_s:
            raise ValidationError("requested ttl exceeds the sensitive-credential policy")
        current = self._now(now)
        too_short = False
        for approval in await self.repo.by_task(task_id):
            if (
                approval.credential_id == credential_id
                and approval.owner_uid == owner_uid
                and approval.consumed_by_lease_id is None
                and approval.is_satisfied(current, dual=policy.dual_approval)
            ):
                # P1-1: an approval only authorises a lease no longer than the
                # TTL the approver reviewed; otherwise a 60s approval could
                # mint an hour-long credential lease.
                if ttl_s > min(approval.requested_ttl_s, policy.max_ttl_s):
                    too_short = True
                    continue
                return approval
        self._metrics.record("approval", "required")
        if too_short:
            raise ForbiddenError(
                "approved request ttl is shorter than the requested lease",
                code="approval_required",
            )
        raise ForbiddenError(
            "credential use requires an approved request", code="approval_required"
        )

    async def consume(
        self,
        approval: CredentialApproval,
        lease_id: str,
        *,
        now: datetime | None = None,
    ) -> CredentialApproval:
        current = self._now(now)
        updated = approval.model_copy(update={"consumed_by_lease_id": lease_id})
        await self.repo.save(updated)
        await append_audit(
            self._audit,
            "credential.approval_consumed",
            approval.owner_uid,
            {
                "approval_id": approval.approval_id,
                "credential_id": approval.credential_id,
                "lease_id": lease_id,
            },
            now=current,
        )
        return updated

    async def sweep_expired(self, now: datetime | None = None) -> int:
        return await self.repo.sweep_expired(self._now(now))


class LeaseService:
    """Issue/renew/revoke orchestration with fail-closed revalidation."""

    def __init__(
        self,
        repo: LeaseRepo,
        *,
        task_window_lookup: Callable[[str], Awaitable[TaskWindow | None]] | None = None,
        credential_lookup: Callable[[str], Awaitable[Credential | None]] | None = None,
        policy: CredentialPolicyClient | None = None,
        approvals: ApprovalService | None = None,
        audit: AuditRepo | None = None,
        revocation_list: RevocationListLike | None = None,
        clock: Callable[[], datetime] | None = None,
        max_renews: int = DEFAULT_MAX_RENEWS,
        renew_threshold: float = DEFAULT_RENEW_THRESHOLD,
        max_ttl_s: int = DEFAULT_MAX_LEASE_TTL_S,
        metrics: LeaseMetrics | None = None,
        subject_resolver: SubjectResolver | None = None,
    ) -> None:
        if isinstance(max_renews, bool) or not isinstance(max_renews, int) or max_renews < 0:
            raise ValidationError("max_renews must be a non-negative integer")
        if not 0.0 < renew_threshold < 1.0:
            raise ValidationError("renew_threshold must be between 0 and 1")
        if isinstance(max_ttl_s, bool) or not isinstance(max_ttl_s, int) or max_ttl_s <= 0:
            raise ValidationError("max_ttl_s must be a positive integer")
        self.repo = repo
        self._lookup = task_window_lookup
        self._credentials = credential_lookup
        self._policy = policy
        self._approvals = approvals
        self._audit = audit
        self._revocations = revocation_list
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_renews = max_renews
        self._threshold = renew_threshold
        self._max_ttl = max_ttl_s
        self._metrics = metrics or NullLeaseMetrics()
        self._subjects = subject_resolver
        self._locks: dict[str, asyncio.Lock] = {}

    def _now(self, now: datetime | None) -> datetime:
        return require_aware(now if now is not None else self._clock())

    def _lock(self, lease_id: str) -> asyncio.Lock:
        lock = self._locks.get(lease_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[lease_id] = lock
        return lock

    def _audit_now(self) -> datetime:
        return self._now(None)

    async def _prefix_revoked(self, owner_uid: str, host: str | None) -> bool:
        if self._revocations is None:
            return False
        markers = [f"owner:{owner_uid}"]
        if host:
            markers.append(f"host:{host}")
        try:
            return any([await self._revocations.is_prefix_revoked(m) for m in markers])
        except Exception:  # noqa: BLE001 - revocation backend failure is fail-closed
            return True

    def _effective_ttl(
        self,
        ttl_s: int,
        now: datetime,
        window_closes_at: datetime | None,
        credential_expires_at: datetime | None,
    ) -> int:
        if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or ttl_s <= 0:
            raise ValidationError("lease ttl_s must be a positive integer")
        limits = [ttl_s, self._max_ttl]
        if window_closes_at is not None:
            limits.append(int((window_closes_at - now).total_seconds()))
        if credential_expires_at is not None:
            limits.append(int((credential_expires_at - now).total_seconds()))
        effective = min(limits)
        if effective <= 0:
            raise ForbiddenError("credential lease window is closed", code="lease_expired")
        return effective

    async def issue(
        self,
        credential_id: str,
        *,
        task_id: str,
        owner_uid: str,
        ttl_s: int,
        host: str | None = None,
        scope: dict[str, Any] | None = None,
        window_closes_at: datetime | None = None,
        credential_expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> CredentialLease:
        current = self._now(now)
        if self._lookup is not None:
            window = await self._lookup(task_id)
            if window is None:
                raise ForbiddenError("task is unknown", code="lease_revoked")
            if window.owner_uid != owner_uid:
                raise ForbiddenError("task owner mismatch", code="lease_revoked")
            if not window.contains(current):
                raise ForbiddenError("task window is closed", code="lease_expired")
            if window_closes_at is None:
                window_closes_at = window.closes_at
        if self._credentials is not None:
            credential = await self._credentials(credential_id)
            if (
                credential is None
                or credential.owner_uid != owner_uid
                or not credential.is_active(current)
            ):
                raise ForbiddenError("credential is not active", code="lease_revoked")
            # P2-17: a lease may not be bound to a different host or widen the
            # credential's granted scope.
            if host is None:
                host = credential.host
            elif host != credential.host:
                raise ForbiddenError(
                    "lease host does not match the credential", code="lease_revoked"
                )
            if scope is not None and not scope_is_subset(scope, credential.scope):
                raise ForbiddenError(
                    "lease scope exceeds the credential scope", code="policy_denied"
                )
            if credential_expires_at is None:
                credential_expires_at = credential.expires_at
        effective = self._effective_ttl(ttl_s, current, window_closes_at, credential_expires_at)
        if await self._prefix_revoked(owner_uid, host):
            raise ForbiddenError("owner is on the revocation list", code="lease_revoked")
        # P2-2: LeaseService is a public domain entry point (API/distributor may
        # inject it); issue must enforce the same PEP-3 decision as renew.
        if not await self._policy_request_allowed(
            credential_id=credential_id,
            task_id=task_id,
            owner_uid=owner_uid,
            host=host,
            scope=dict(scope or {}),
        ):
            raise ForbiddenError(
                "credential use denied by policy", code="policy_denied"
            )
        approval = None
        if self._approvals is not None:
            approval = await self._approvals.require(
                credential_id,
                task_id=task_id,
                owner_uid=owner_uid,
                ttl_s=effective,
                now=current,
            )
        lease = CredentialLease(
            lease_id=uuid.uuid4().hex,
            credential_id=credential_id,
            task_id=task_id,
            owner_uid=owner_uid,
            host=host,
            scope=dict(scope or {}),
            issued_at=current,
            expires_at=current + timedelta(seconds=effective),
            ttl_s=effective,
            max_renews=self._max_renews,
            approval_ids=(approval.approval_id,) if approval is not None else (),
        )
        await self.repo.create(lease)
        if approval is not None and self._approvals is not None:
            await self._approvals.consume(approval, lease.lease_id, now=current)
        await append_audit(
            self._audit,
            "credential.lease_issued",
            owner_uid,
            {
                "lease_id": lease.lease_id,
                "credential_id": credential_id,
                "task_id": task_id,
                "ttl_s": effective,
                "approval_ids": list(lease.approval_ids),
            },
            now=current,
        )
        self._metrics.record("lease_issue", "allowed")
        return lease

    async def validate(
        self, lease_id: str, *, task_id: str, owner_uid: str, now: datetime | None = None
    ) -> CredentialLease:
        lease = await self.repo.get(lease_id)
        if lease is None:
            raise NotFound("credential lease not found")
        if lease.task_id != task_id or lease.owner_uid != owner_uid:
            raise ForbiddenError("lease binding mismatch", code="lease_revoked")
        current = self._now(now)
        if lease.status is LeaseStatus.REVOKED:
            raise ForbiddenError("credential lease revoked", code="lease_revoked")
        if lease.status is LeaseStatus.EXPIRED or current >= lease.expires_at:
            if lease.status is not LeaseStatus.EXPIRED:
                await self.repo.save(lease.expired(current))
            raise ForbiddenError("credential lease expired", code="lease_expired")
        return lease

    async def _revoke_and_raise(
        self, lease: CredentialLease, reason: str, *, code: str = "lease_revoked"
    ) -> None:
        current = self._audit_now()
        await self.repo.save(lease.revoked(current, reason))
        await append_audit(
            self._audit,
            "credential.lease_revoked",
            "system:lease",
            {"lease_id": lease.lease_id, "reason": reason},
            now=current,
        )
        self._metrics.record("lease_renew", "revoked")
        raise ForbiddenError("credential lease is no longer valid", code=code)

    async def renew(
        self, lease_id: str, *, now: datetime | None = None
    ) -> CredentialLease:
        async with self._lock(lease_id):
            lease = await self.repo.get(lease_id)
            if lease is None:
                raise NotFound("credential lease not found")
            current = self._now(now)
            if lease.status is LeaseStatus.REVOKED:
                raise ForbiddenError("credential lease revoked", code="lease_revoked")

            window = await self._window(lease, current)
            credential = await self._credential(lease)
            await self._policy_check(lease)
            if lease.status is LeaseStatus.EXPIRED or current >= lease.expires_at:
                await self.repo.save(lease.expired(current))
                raise ForbiddenError("credential lease expired", code="lease_expired")

            closes = window.closes_at if window is not None else None
            expires = credential.expires_at if credential is not None else None
            ttl = self._effective_ttl(lease.ttl_s, current, closes, expires)
            renewed = lease.renewed(current, ttl)
            try:
                await self.repo.save(renewed)
            except Conflict:
                # Strict CAS lost the race: a concurrent revoke/expire or a
                # competing renewal won.  Fail closed without reviving.
                latest = await self.repo.get(lease_id)
                if latest is not None and latest.status is LeaseStatus.REVOKED:
                    raise ForbiddenError(
                        "credential lease revoked", code="lease_revoked"
                    ) from None
                if latest is not None and (
                    latest.status is LeaseStatus.EXPIRED
                    or current >= latest.expires_at
                ):
                    raise ForbiddenError(
                        "credential lease expired", code="lease_expired"
                    ) from None
                raise
            await append_audit(
                self._audit,
                "credential.lease_renewed",
                lease.owner_uid,
                {
                    "lease_id": lease.lease_id,
                    "renew_count": renewed.renew_count,
                    "ttl_s": renewed.ttl_s,
                },
                now=current,
            )
            self._metrics.record("lease_renew", "allowed")
            return renewed

    async def _window(
        self, lease: CredentialLease, now: datetime
    ) -> TaskWindow | None:
        if self._lookup is None:
            return None
        window = await self._lookup(lease.task_id)
        if window is None:
            await self._revoke_and_raise(lease, "task_unknown")
        if window.owner_uid != lease.owner_uid:
            await self._revoke_and_raise(lease, "task_owner_mismatch")
        if not window.contains(now):
            await self._revoke_and_raise(lease, "outside_task_window")
        return window

    async def _credential(self, lease: CredentialLease) -> Credential | None:
        if self._credentials is None:
            return None
        credential = await self._credentials(lease.credential_id)
        current = self._audit_now()
        if credential is None or not credential.is_active(current):
            await self._revoke_and_raise(lease, "credential_inactive")
        return credential

    async def _policy_request_allowed(
        self,
        *,
        credential_id: str,
        task_id: str,
        owner_uid: str,
        host: str | None,
        scope: dict[str, Any],
    ) -> bool:
        """PEP-3 check shared by ``issue`` and ``renew`` (fail-closed)."""

        if self._policy is None:
            return True
        subject = None
        if self._subjects is not None:
            try:
                subject = await self._subjects(owner_uid, self._audit_now())
            except Exception:  # noqa: BLE001 - directory outage fails closed
                return False
        request = CredentialUseRequest(
            credential_id=credential_id,
            task_id=task_id,
            owner_uid=owner_uid,
            host=host,
            scope=dict(scope),
            subject=subject,
        )
        try:
            return decision_allowed(await decide_credential_use(self._policy, request))
        except Exception:  # noqa: BLE001 - policy failure denies (fail-closed)
            return False

    async def _policy_check(self, lease: CredentialLease) -> None:
        if self._policy is None:
            return
        allowed = await self._policy_request_allowed(
            credential_id=lease.credential_id,
            task_id=lease.task_id,
            owner_uid=lease.owner_uid,
            host=lease.host,
            scope=lease.scope,
        )
        if not allowed:
            await self._revoke_and_raise(lease, "policy_denied", code="policy_denied")

    async def ensure_active(
        self,
        credential_id: str,
        *,
        task_id: str,
        owner_uid: str,
        ttl_s: int,
        host: str | None = None,
        scope: dict[str, Any] | None = None,
        window_closes_at: datetime | None = None,
        credential_expires_at: datetime | None = None,
        now: datetime | None = None,
    ) -> CredentialLease:
        current = self._now(now)
        reusable: CredentialLease | None = None
        for lease in await self.repo.by_task(task_id):
            if lease.credential_id != credential_id or lease.owner_uid != owner_uid:
                continue
            if lease.status is LeaseStatus.REVOKED:
                # Revocation is a hard stop: never mint a replacement.
                raise ForbiddenError("credential lease revoked", code="lease_revoked")
            if lease.status is LeaseStatus.EXPIRED or current >= lease.expires_at:
                continue
            reusable = lease
            break
        if reusable is not None:
            if reusable.needs_renewal(current, self._threshold):
                try:
                    return await self.renew(reusable.lease_id, now=current)
                except ValidationError:
                    # P1-4: renewal budget exhausted mid-task; reissue a fresh
                    # lease (still subject to policy/approval) instead of
                    # failing every subsequent credential use.
                    pass
            else:
                return await self.validate(
                    reusable.lease_id,
                    task_id=task_id,
                    owner_uid=owner_uid,
                    now=current,
                )
        return await self.issue(
            credential_id,
            task_id=task_id,
            owner_uid=owner_uid,
            ttl_s=ttl_s,
            host=host,
            scope=scope,
            window_closes_at=window_closes_at,
            credential_expires_at=credential_expires_at,
            now=current,
        )

    async def revoke(
        self, lease_id: str, *, reason: str, actor: str, now: datetime | None = None
    ) -> None:
        # P2-3: revoke and renew share the per-lease lock so an in-process
        # revoke cannot be overwritten by a renew that read the old row.
        async with self._lock(lease_id):
            lease = await self.repo.get(lease_id)
            if lease is None:
                raise NotFound("credential lease not found")
            current = self._now(now)
            if lease.status is not LeaseStatus.REVOKED:
                await self.repo.save(lease.revoked(current, reason))
        await append_audit(
            self._audit,
            "credential.lease_revoked",
            actor,
            {"lease_id": lease_id, "reason": reason},
            now=current,
        )
        self._metrics.record("lease_revoke", "allowed")

    async def revoke_task(
        self, task_id: str, *, reason: str, actor: str, now: datetime | None = None
    ) -> int:
        current = self._now(now)
        revoked = 0
        for lease in await self.repo.by_task(task_id):
            if lease.status is not LeaseStatus.REVOKED:
                await self.repo.save(lease.revoked(current, reason))
                revoked += 1
        if revoked:
            await append_audit(
                self._audit,
                "credential.lease_revoked",
                actor,
                {"task_id": task_id, "reason": reason, "count": revoked},
                now=current,
            )
            self._metrics.record("lease_revoke", "allowed")
        return revoked

    async def revoke_for_credential(
        self,
        credential_id: str,
        *,
        reason: str,
        actor: str,
        now: datetime | None = None,
    ) -> int:
        """Revoke every lease issued from one credential (leak response)."""

        current = self._now(now)
        count = await self.repo.revoke_by_credential(
            credential_id, reason=reason, now=current
        )
        if count:
            await append_audit(
                self._audit,
                "credential.lease_revoked",
                actor,
                {
                    "credential_id": credential_id,
                    "reason": reason,
                    "count": count,
                },
                now=current,
            )
            self._metrics.record("lease_revoke", "allowed")
        return count

    async def revoke_prefix(
        self,
        *,
        owner_uid: str | None = None,
        host: str | None = None,
        reason: str,
        actor: str,
        now: datetime | None = None,
    ) -> int:
        if owner_uid is None and host is None:
            raise ValidationError("revoke_prefix requires owner_uid or host")
        current = self._now(now)
        count = await self.repo.revoke_prefix(
            owner_uid=owner_uid, host=host, reason=reason, now=current
        )
        if self._revocations is not None:
            if owner_uid is not None:
                await self._revocations.revoke_prefix_marker(f"owner:{owner_uid}")
            if host is not None:
                await self._revocations.revoke_prefix_marker(f"host:{host}")
        await append_audit(
            self._audit,
            "credential.lease_revoke_prefix",
            actor,
            {
                "owner_uid": owner_uid,
                "host": host,
                "reason": reason,
                "count": count,
            },
            now=current,
        )
        self._metrics.record("lease_revoke_prefix", "allowed")
        return count

    async def sweep_expired(self, now: datetime | None = None) -> int:
        return await self.repo.sweep_expired(self._now(now))

    async def list_for_credential(self, credential_id: str) -> list[CredentialLease]:
        return await self.repo.by_credential(credential_id)

    async def active_for_owner(self, owner_uid: str) -> list[CredentialLease]:
        return await self.repo.by_owner(owner_uid, active_only=True)


__all__ = [
    "DEFAULT_APPROVAL_TTL_S",
    "DEFAULT_APPROVER_ROLES",
    "DEFAULT_MAX_LEASE_TTL_S",
    "DEFAULT_MAX_RENEWS",
    "DEFAULT_RENEW_THRESHOLD",
    "ApprovalActor",
    "ApprovalRepo",
    "ApprovalService",
    "ApprovalStatus",
    "CredentialApproval",
    "CredentialLease",
    "CredentialPolicyClient",
    "CredentialUseRequest",
    "LeaseMetrics",
    "LeaseRepo",
    "LeaseService",
    "LeaseStatus",
    "NullLeaseMetrics",
    "RevocationListLike",
    "SensitiveCredentialPolicy",
    "SensitivePolicyRepo",
    "build_credential_decision_request",
    "decide_credential_use",
    "decision_allowed",
]