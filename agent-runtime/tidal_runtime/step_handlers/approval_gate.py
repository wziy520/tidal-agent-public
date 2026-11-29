"""approval_gate: human approval suspension bound to action + args hash.

Approval tokens are short-lived, arg-hash-bound and executed outside the
sandbox: this step never receives approver credentials.
"""

from __future__ import annotations

import hashlib
import hmac
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    canonical_bytes,
    context_value,
    failure,
    owner_uid,
    resolved_inputs,
    task_id,
    tenant_id,
)

#: Human approval window.  Five minutes (the old default) expired long before
#: a real reviewer opened the workbench; each re-dispatched attempt would then
#: fail the whole workflow.  A gate may override it with ``expires_in_s``.
DEFAULT_APPROVAL_TTL_S = 86_400

POLICY_APPROVALS = {
    "none": 0,
    "single": 1,
    "two_party": 2,
    "dual_control": 2,
    "four_eyes": 2,
}
CONTROL_KEYS = frozenset(
    {"action", "policy", "approvers", "approval_id", "args", "expires_in_s"}
)
TOKEN_PREFIX = "approval:v1:"


def sign_approval_token(
    secret: str,
    approval_id: str,
    args_hash: str,
    expires_at: datetime,
) -> str:
    """Return a short-lived HMAC-signed approval token (server verifiable)."""

    if not secret:
        raise ValueError("approval signing secret is required")
    expiry = int(expires_at.timestamp())
    message = f"{approval_id}|{args_hash}|{expiry}".encode()
    signature = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"{TOKEN_PREFIX}{expiry}:{signature}"


def verify_approval_token(
    token: str,
    *,
    secret: str,
    approval_id: str,
    args_hash: str,
    now: datetime | None = None,
) -> bool:
    """Verify token signature, binding (approval_id/args_hash) and expiry."""

    if not isinstance(token, str) or not secret:
        return False
    if not token.startswith(TOKEN_PREFIX):
        return False
    body = token[len(TOKEN_PREFIX) :]
    expiry_text, separator, signature = body.partition(":")
    if not separator or not expiry_text.isdigit():
        return False
    expiry = int(expiry_text)
    current = now or datetime.now(UTC)
    if current.timestamp() >= expiry:
        return False
    expected = hmac.new(
        secret.encode(),
        f"{approval_id}|{args_hash}|{expiry}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected, signature)


@dataclass(frozen=True)
class ApprovalRecord:
    approval_id: str
    action: str
    args_hash: str
    approvers: tuple[str, ...]
    approved_by: tuple[str, ...]
    required: int
    state: str
    created_at: datetime
    expires_at: datetime
    token: str
    # Ownership/routing metadata persisted with the approval so the control
    # plane can authorise signers without trusting sandbox-supplied identity.
    task_id: str = ""
    tenant_id: str = ""
    owner_uid: str = ""
    policy: str = ""
    note: str = ""

    def with_approval(self, uid: str, now: datetime) -> ApprovalRecord:
        if uid in self.approved_by:
            return self
        approved = (*self.approved_by, uid)
        state = "approved" if len(approved) >= self.required else "pending"
        return replace(self, approved_by=approved, state=state)


class ApprovalStore(Protocol):
    async def get(self, approval_id: str) -> ApprovalRecord | None: ...

    async def upsert(self, record: ApprovalRecord) -> ApprovalRecord: ...


class InMemoryApprovalStore:
    """Development/test store; production uses the approval repository."""

    def __init__(self) -> None:
        self._records: dict[str, ApprovalRecord] = {}

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        return self._records.get(approval_id)

    async def upsert(self, record: ApprovalRecord) -> ApprovalRecord:
        self._records[record.approval_id] = record
        return record

    def approve(
        self, approval_id: str, uid: str, now: datetime | None = None
    ) -> ApprovalRecord:
        record = self._records[approval_id]
        if uid not in record.approvers:
            raise ValueError("approver is not listed on the approval record")
        updated = record.with_approval(uid, now or datetime.now(UTC))
        self._records[approval_id] = updated
        return updated

    def reject(self, approval_id: str, uid: str | None = None) -> ApprovalRecord:
        record = self._records[approval_id]
        if uid is not None and uid not in record.approvers:
            raise ValueError("approver is not listed on the approval record")
        updated = replace(record, state="rejected")
        self._records[approval_id] = updated
        return updated


class ApprovalGateHandler:
    name = "approval_gate"

    def __init__(
        self,
        store: ApprovalStore,
        *,
        notifier: Any = None,
        clock: Any = None,
        ttl_s: int = DEFAULT_APPROVAL_TTL_S,
        secret: str | None = None,
    ) -> None:
        self._store = store
        self._notifier = notifier
        self._clock = clock or (lambda: datetime.now(UTC))
        self._ttl_s = ttl_s
        self._secret = secret or ""

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            binder = getattr(self._store, "bind_task", None)
            if callable(binder):
                binder(task_id(ctx), tenant_id(ctx), owner_uid(ctx))
            inputs = resolved_inputs(step, ctx)
            action = str(inputs.get("action") or "unspecified")
            policy = str(inputs.get("policy") or "two_party")
            if policy not in POLICY_APPROVALS:
                raise FatalError(f"unknown approval policy: {policy}")
            required = POLICY_APPROVALS[policy]
            args = inputs.get("args")
            if args is None:
                args = {
                    key: value
                    for key, value in inputs.items()
                    if key not in CONTROL_KEYS
                }
            if not isinstance(args, dict):
                raise FatalError("approval args must be an object")
            args_hash = hashlib.sha256(canonical_bytes(args)).hexdigest()
            approval_id = str(
                inputs.get("approval_id")
                or hashlib.sha256(
                    f"{task_id(ctx)}|{step.id}|{action}|{args_hash}".encode()
                ).hexdigest()[:32]
            )
            raw_approvers = (
                inputs.get("approvers") or context_value(ctx, "approvers", []) or []
            )
            if isinstance(raw_approvers, str):
                raw_approvers = [raw_approvers]
            if not isinstance(raw_approvers, (list, tuple)):
                raise FatalError("approvers must be a list of user ids")
            approvers = tuple(
                dict.fromkeys(str(uid) for uid in raw_approvers if str(uid))
            )
            now = self._clock()
            ttl_s = int(inputs.get("expires_in_s") or self._ttl_s)
            if required == 0:
                expires_at = now + timedelta(seconds=ttl_s)
                token = self._token(approval_id, args_hash, expires_at)
                return self._result(
                    step,
                    {
                        "approval_id": approval_id,
                        "approval_token": token,
                        "approval_record": {
                            "approval_id": approval_id,
                            "action": action,
                            "args_hash": args_hash,
                            "policy": policy,
                            "approvers": list(approvers),
                            "approved_by": [],
                            "state": "approved",
                            "token": token,
                        },
                        "policy": policy,
                    },
                    detail={"auto_approved": True, "args_hash": args_hash},
                )
            if not approvers:
                raise FatalError("approval gate requires approvers")
            if len(approvers) < required:
                raise FatalError(
                    f"approval policy {policy} requires {required} distinct approvers"
                )
            record = await self._store.get(approval_id)
            if record is not None:
                if record.args_hash != args_hash:
                    raise FatalError(
                        "approval arguments changed after the gate was opened"
                    )
                if now >= record.expires_at:
                    raise FatalError("approval expired")
                if record.state == "rejected":
                    raise FatalError("approval rejected")
                if len(record.approved_by) >= required:
                    return self._result(
                        step,
                        {
                            "approval_id": record.approval_id,
                            "approval_token": record.token,
                            "approved_by": list(record.approved_by),
                            "approval_record": self._record_payload(record, policy),
                            "policy": policy,
                        },
                        detail={
                            "expires_at": record.expires_at.isoformat(),
                            "args_hash": args_hash,
                        },
                    )
                return StepResult.suspended(self._pending(record, required, policy))
            expires_at = now + timedelta(seconds=ttl_s)
            record = ApprovalRecord(
                approval_id=approval_id,
                action=action,
                args_hash=args_hash,
                approvers=approvers,
                approved_by=(),
                required=required,
                state="pending",
                created_at=now,
                expires_at=expires_at,
                token=self._token(approval_id, args_hash, expires_at),
                task_id=task_id(ctx),
                tenant_id=tenant_id(ctx),
                owner_uid=owner_uid(ctx),
                policy=policy,
                note=str(inputs.get("note") or ""),
            )
            await self._store.upsert(record)
            await self._notify_approvers(ctx, record, policy)
            return StepResult.suspended(self._pending(record, required, policy))
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - store outages retry
            return StepResult.retryable(str(exc) or "approval gate failed")

    async def _notify_approvers(
        self, ctx: Any, record: ApprovalRecord, policy: str
    ) -> None:
        adapter = self._notifier or getattr(ctx, "notifier", None)
        if adapter is None:
            return
        payload = {
            "approval_id": record.approval_id,
            "action": record.action,
            "policy": policy,
            "task_id": task_id(ctx),
            "requested_by": owner_uid(ctx),
        }
        for approver in record.approvers:
            try:
                await adapter.notify(approver, "approval.required", payload)
            except Exception:  # noqa: BLE001 - notification retried by notifier
                continue

    @staticmethod
    def _pending(
        record: ApprovalRecord, required: int, policy: str
    ) -> dict[str, Any]:
        return {
            "approval_id": record.approval_id,
            "action": record.action,
            "policy": policy,
            "required": required,
            "approvals": len(record.approved_by),
            "approvers": list(record.approvers),
            "expires_at": record.expires_at.isoformat(),
        }

    @staticmethod
    def _record_payload(record: ApprovalRecord, policy: str) -> dict[str, Any]:
        return {
            "approval_id": record.approval_id,
            "action": record.action,
            "args_hash": record.args_hash,
            "policy": policy,
            "required": record.required,
            "approvers": list(record.approvers),
            "approved_by": list(record.approved_by),
            "state": record.state,
            "token": record.token,
            "expires_at": record.expires_at.isoformat(),
        }

    @staticmethod
    def _result(
        step: StepDef, outputs: dict[str, Any], *, detail: dict[str, Any]
    ) -> StepResult:
        for name in step.outputs:
            outputs.setdefault(str(name), outputs["approval_record"])
        return StepResult.ok(outputs, detail=detail)

    def _token(
        self, approval_id: str, args_hash: str, expires_at: datetime
    ) -> str:
        if self._secret:
            return sign_approval_token(
                self._secret, approval_id, args_hash, expires_at
            )
        digest = hashlib.sha256(f"{approval_id}|{args_hash}".encode()).hexdigest()
        return f"approval:{digest[:32]}"