"""Bridge E1 lifecycle offboarding to immediate PAT revocation.

The saga already revokes leases and disables the account.  This decorator adds
the E6b side effect: ``PatStore.revoke_prefix`` for ``offboard``/``leave`` so
``pat_`` tokens stop working the moment the identity event is processed.
"""

from __future__ import annotations

from typing import Any

from services.apiserver.services.audit_service import AuditService
from services.identity_sync.saga import LifecycleEventKind
from tidal.selfservice import PatStore

REVOKING_KINDS = frozenset(
    {LifecycleEventKind.OFFBOARD, LifecycleEventKind.LEAVE}
)


class PatAwareLifecycleSaga:
    def __init__(
        self,
        saga,  # noqa: ANN001 - LifecycleSaga, duck-typed for tests
        pat_store: PatStore | None,
        *,
        audit: AuditService | None = None,
    ) -> None:
        self._saga = saga
        self._pat_store = pat_store
        self._audit = audit

    async def handle(self, event):  # noqa: ANN001, ANN201 - lifecycle event
        result = await self._saga.handle(event)
        if self._pat_store is None or event.kind not in REVOKING_KINDS:
            return result
        revoked = await self._pat_store.revoke_prefix(
            event.uid, reason=event.kind.value, now=event.occurred_at
        )
        if revoked and self._audit is not None:
            await self._audit.append(
                tenant_id=None,
                actor="system:identity",
                action="pat.revoked_prefix",
                resource_type="personal_access_token",
                resource_id=event.uid,
                payload={
                    "reason": event.kind.value,
                    "revoked": revoked,
                    "event_id": event.event_id,
                },
                request_id="",
            )
        return result

    def __getattr__(self, name: str) -> Any:
        return getattr(self._saga, name)


__all__ = ["PatAwareLifecycleSaga"]