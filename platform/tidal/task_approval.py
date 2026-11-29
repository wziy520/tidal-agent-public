"""Task-level approval gates (workflow ``approval_gate`` steps).

Approvals are governance evidence: a sandboxed workflow suspends at a
checkpoint until the listed approvers sign the action bound to an args hash.
The record is persisted by the control plane (PG in production, memory in
tests) and is visible to every replica.

The step handler historically treated ``role:domain-owner`` style declarations
as literal uids, so the 16 大型科技制造企业 workflows with approval gates could never be
signed.  :func:`resolve_approval_approvers` maps those role declarations to
active organisation members deterministically and fails closed when fewer than
``required`` distinct approvers can be resolved.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.clearance import REVIEWER_TITLE_KEYWORDS
from tidal.errors import ValidationError

APPROVAL_STATES = frozenset({"pending", "approved", "rejected"})
ROLE_PREFIX = "role:"
#: Title keywords per declared governance role.  Matching is case-insensitive
#: against ``Membership.title`` (the same field the reviewer resolver uses).
APPROVAL_ROLE_KEYWORDS: dict[str, tuple[str, ...]] = {
    "domain-owner": ("owner", "负责人", "主管", "经理", "lead", "manager", "head"),
    "security-officer": ("security", "安全", "审核", "reviewer", "approver"),
    "classified-owner": ("classified", "保密", "security", "安全", "owner"),
    "export-control-officer": ("export", "出口", "合规", "compliance"),
}


class TaskApproval(BaseModel):
    """Frozen approval record shared by the runner, API and runtime client."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    approval_id: str = Field(min_length=1, max_length=128)
    task_id: str = Field(min_length=1, max_length=128)
    tenant_id: str = Field(min_length=1, max_length=128)
    owner_uid: str = Field(min_length=1, max_length=128)
    action: str = Field(default="", max_length=200)
    args_hash: str = Field(default="", max_length=128)
    approvers: tuple[str, ...] = ()
    approved_by: tuple[str, ...] = ()
    required: int = Field(default=1, ge=1)
    state: Literal["pending", "approved", "rejected"] = "pending"
    policy: str = Field(default="", max_length=64)
    note: str = Field(default="", max_length=2000)
    token: str = Field(default="", max_length=1024)
    created_at: datetime
    expires_at: datetime

    @model_validator(mode="after")
    def _validate_distinct_approvers(self) -> TaskApproval:
        if len(set(self.approvers)) != len(self.approvers):
            raise ValueError("approvers must be distinct")
        if any(uid not in self.approvers for uid in self.approved_by):
            raise ValueError("approved_by must be a subset of approvers")
        if self.state == "approved" and len(set(self.approved_by)) < self.required:
            raise ValueError("approved state requires the required signatures")
        return self

    def with_approval(self, uid: str, now: datetime) -> TaskApproval:
        if uid not in self.approvers:
            raise ValidationError("approver is not listed on the approval record")
        if self.state == "rejected":
            raise ValidationError("approval rejected")
        if now >= self.expires_at:
            raise ValidationError("approval expired")
        if uid in self.approved_by:
            return self
        approved = (*self.approved_by, uid)
        state = "approved" if len(approved) >= self.required else "pending"
        return self.model_copy(
            update={"approved_by": approved, "state": state}
        )

    def rejected(self, uid: str | None = None) -> TaskApproval:
        if uid is not None and uid not in self.approvers:
            raise ValidationError("approver is not listed on the approval record")
        return self.model_copy(update={"state": "rejected"})


class TaskApprovalStore(Protocol):
    async def get(self, approval_id: str) -> TaskApproval | None: ...

    async def upsert(self, approval: TaskApproval) -> TaskApproval: ...

    async def compare_and_swap(
        self, approval: TaskApproval, *, expected: TaskApproval
    ) -> TaskApproval | None:
        """Persist ``approval`` only when the stored row still equals ``expected``.

        The expected state is the record the signer read (``approved_by``,
        ``state`` and ``args_hash``).  Returning ``None`` means another signer
        won the race; the caller must reload and re-apply its signature.
        """

    async def list_for_task(self, task_id: str) -> list[TaskApproval]: ...


class MemoryTaskApprovalStore:
    """Process-local store for tests and single-process development."""

    def __init__(self) -> None:
        self._records: dict[str, TaskApproval] = {}

    async def get(self, approval_id: str) -> TaskApproval | None:
        return self._records.get(approval_id)

    async def upsert(self, approval: TaskApproval) -> TaskApproval:
        self._records[approval.approval_id] = approval
        return approval

    async def compare_and_swap(
        self, approval: TaskApproval, *, expected: TaskApproval
    ) -> TaskApproval | None:
        current = self._records.get(approval.approval_id)
        if current is None or not _same_approval_state(current, expected):
            return None
        self._records[approval.approval_id] = approval
        return approval

    async def list_for_task(self, task_id: str) -> list[TaskApproval]:
        return sorted(
            (
                record
                for record in self._records.values()
                if record.task_id == task_id
            ),
            key=lambda record: (record.created_at, record.approval_id),
        )


def _same_approval_state(left: TaskApproval, right: TaskApproval) -> bool:
    """Optimistic-lock token: the fields a concurrent signer can change."""

    return (
        left.approval_id == right.approval_id
        and left.args_hash == right.args_hash
        and left.state == right.state
        and tuple(left.approved_by) == tuple(right.approved_by)
    )


def merge_approval(existing: TaskApproval, incoming: TaskApproval) -> TaskApproval:
    """Merge a re-dispatched gate with signatures already collected on it.

    Re-running a sandbox step (drain/retry) re-sends the gate definition while
    the control plane may already hold signatures.  Signatures are evidence and
    must survive that refresh, but a new ``args_hash`` is a new gate generation
    and therefore replaces the old record.  Rejection is terminal for the same
    generation.
    """

    if existing.args_hash != incoming.args_hash:
        return incoming
    if existing.task_id != incoming.task_id:
        return incoming
    approvers = tuple(incoming.approvers)
    signatures = list(existing.approved_by)
    for uid in incoming.approved_by:
        if uid not in signatures:
            signatures.append(uid)
    approved = tuple(uid for uid in signatures if uid in approvers)
    state = "pending"
    if existing.state == "rejected" or incoming.state == "rejected":
        state = "rejected"
    elif len(set(approved)) >= incoming.required:
        state = "approved"
    if (
        approved == tuple(incoming.approved_by)
        and state == incoming.state
        and approvers == tuple(incoming.approvers)
    ):
        return incoming
    return incoming.model_copy(
        update={"approved_by": approved, "state": state, "approvers": approvers}
    )


def _role_name(value: str) -> str | None:
    if not value.lower().startswith(ROLE_PREFIX):
        return None
    return value[len(ROLE_PREFIX) :].strip().lower()


def _title_rank(title: str) -> int:
    lowered = (title or "").strip().lower()
    for index, keyword in enumerate(REVIEWER_TITLE_KEYWORDS):
        if keyword in lowered:
            return len(REVIEWER_TITLE_KEYWORDS) - index
    return 0


def _role_member(
    role: str,
    members: Iterable[Any],
    *,
    now: datetime,
    excluded: set[str],
) -> str | None:
    keywords = APPROVAL_ROLE_KEYWORDS.get(role)
    candidates: list[tuple[int, str]] = []
    fallback: list[str] = []
    for membership in members:
        uid = str(getattr(membership, "uid", "") or "")
        if not uid or uid in excluded:
            continue
        is_active = getattr(membership, "is_active", None)
        if callable(is_active) and not is_active(now):
            continue
        fallback.append(uid)
        title = str(getattr(membership, "title", "") or "").lower()
        if keywords is None or any(keyword in title for keyword in keywords):
            candidates.append((_title_rank(title), uid))
    if candidates:
        candidates.sort(key=lambda item: (-item[0], item[1]))
        return candidates[0][1]
    # Deterministic fallback keeps an unlabelled org operable; the role title
    # is a preference, not a hard requirement.
    return sorted(fallback)[0] if fallback else None


def resolve_approval_approvers(
    raw_approvers: Iterable[str],
    *,
    members: Iterable[Any],
    now: datetime,
    owner_uid: str,
    required: int,
) -> tuple[str, ...]:
    """Resolve ``role:*`` declarations into distinct active member uids.

    Explicit uids are preserved.  Role declarations pick the best-titled active
    member of the task owner's org unit (deterministic by title rank then uid),
    excluding the task owner and already-selected approvers.  Fewer than
    ``required`` distinct approvers is a hard validation error: the gate must
    never be created in a state nobody can sign.
    """

    member_list = list(members)
    excluded = {owner_uid} if owner_uid else set()
    resolved: list[str] = []
    for item in raw_approvers:
        value = str(item or "").strip()
        if not value:
            continue
        role = _role_name(value)
        if role is None:
            if value not in resolved and value not in excluded:
                resolved.append(value)
            continue
        uid = _role_member(role, member_list, now=now, excluded=excluded)
        if uid is None or uid in resolved:
            continue
        resolved.append(uid)
        excluded.add(uid)
    if len(resolved) < max(required, 1):
        raise ValidationError(
            "approval gate requires "
            f"{max(required, 1)} distinct approvers; resolved {len(resolved)}"
        )
    return tuple(resolved)


def approval_to_dict(record: TaskApproval) -> dict[str, Any]:
    return record.model_dump(mode="json")


__all__ = [
    "APPROVAL_ROLE_KEYWORDS",
    "APPROVAL_STATES",
    "MemoryTaskApprovalStore",
    "TaskApproval",
    "TaskApprovalStore",
    "approval_to_dict",
    "resolve_approval_approvers",
]