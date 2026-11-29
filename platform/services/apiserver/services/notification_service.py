"""Per-uid notification preferences and task-event fan-out (US-026, Q-013)."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any

import structlog

from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.notifications import NotificationPreferenceStore
from services.apiserver.services.audit_service import AuditService
from services.apiserver.settings import APISettings
from tidal.distribution import NotificationPreference
from tidal.models import Task
from tidal.ports import Notifier

logger = structlog.get_logger("tidal.apiserver.notifications")

STATE_EVENTS: dict[str, str] = {
    "QUEUED": "task.queued",
    "ADMITTED": "task.admitted",
    "RUNNING": "task.started",
    "CHECKPOINTED": "task.checkpointed",
    "PREEMPTED": "task.preempted",
    "SUCCEEDED": "task.succeeded",
    "FAILED": "task.failed",
    "CANCELLED": "task.cancelled",
    "EXPIRED": "task.expired",
}
SAFE_PAYLOAD_KEYS = frozenset(
    {
        "event",
        "task_id",
        "distribution_id",
        "tenant_id",
        "task_type",
        "kind",
        "state",
        "result_ref",
        "reason",
        # Review workbench (Spec 15): decision + risk are safe for IM cards.
        "review_state",
        "risk_level",
    }
)


class NotificationService:
    def __init__(
        self,
        store: NotificationPreferenceStore | None,
        notifier: Notifier | None,
        audit: AuditService,
        settings: APISettings,
        clock: Callable[[], datetime],
    ) -> None:
        self._store = store
        self._notifier = notifier
        self._audit = audit
        self._settings = settings
        self._clock = clock

    async def get_preference(self, uid: str) -> NotificationPreference:
        stored = await self._store.get(uid) if self._store is not None else None
        if stored is not None:
            return stored
        return NotificationPreference(
            uid=uid,
            channels=list(self._settings.notification_default_channels),
            events=list(self._settings.notification_default_events),
        )

    async def update_preference(
        self,
        *,
        principal: Principal,
        channels: list[str],
        events: list[str],
        im_webhook: str | None,
        email: str | None,
        request_id: str = "",
    ) -> NotificationPreference:
        preference = NotificationPreference(
            uid=principal.uid,
            channels=list(channels),
            events=list(events),
            im_webhook=im_webhook,
            email=email,
        )
        if self._store is not None:
            await self._store.save(preference)
        await self._audit.append(
            tenant_id=principal.tenant_id,
            actor=principal.uid,
            action="notification.preferences_updated",
            resource_type="notification_preference",
            resource_id=principal.uid,
            payload={
                "uid": principal.uid,
                "channels": list(preference.channels),
                "events": list(preference.events),
            },
            request_id=request_id,
        )
        return preference

    async def notify_task_state(
        self,
        task: Task,
        event: str | None = None,
        *,
        request_id: str = "",
    ) -> bool:
        name = event or STATE_EVENTS.get(task.state.value, f"task.{task.state.value.lower()}")
        payload = {
            "event": name,
            "task_id": task.id,
            "tenant_id": task.tenant_id,
            "task_type": task.task_type.value,
            "state": task.state.value,
        }
        return await self._dispatch(
            task.owner_uid, name, payload, request_id=request_id
        )

    async def notify_event(
        self, uid: str, event: str, payload: dict[str, Any]
    ) -> bool:
        safe = {
            key: value
            for key, value in payload.items()
            if key in SAFE_PAYLOAD_KEYS
        }
        safe["event"] = event
        return await self._dispatch(uid, event, safe)

    async def _dispatch(
        self,
        uid: str,
        event: str,
        payload: dict[str, Any],
        *,
        request_id: str = "",
    ) -> bool:
        preference = await self._resolve(uid)
        if not preference.wants(event):
            return False
        if self._notifier is None:
            return False
        try:
            await self._notifier.notify(
                uid,
                event,
                {**payload, "channels": list(preference.channels)},
            )
        except Exception as exc:  # noqa: BLE001 - notifications never break tasks
            logger.warning(
                "notification_failed",
                uid=uid,
                notify_event=event,
                error=type(exc).__name__,
            )
            await self._safe_audit(
                uid,
                "notification.failed",
                {"uid": uid, "event": event, "reason": type(exc).__name__},
                request_id,
            )
            return False
        await self._safe_audit(
            uid,
            "notification.dispatched",
            {
                "uid": uid,
                "event": event,
                "channels": list(preference.channels),
            },
            request_id,
        )
        return True

    async def _resolve(self, uid: str) -> NotificationPreference:
        if self._store is not None:
            stored = await self._store.get(uid)
            if stored is not None:
                return stored
        return NotificationPreference(uid=uid)

    async def _safe_audit(
        self,
        uid: str,
        action: str,
        payload: dict[str, Any],
        request_id: str,
    ) -> None:
        try:
            await self._audit.append(
                tenant_id=None,
                actor=uid,
                action=action,
                resource_type="notification",
                resource_id=uid,
                payload=payload,
                request_id=request_id,
            )
        except Exception as exc:  # noqa: BLE001 - audit must not break delivery
            logger.error("notification_audit_failed", error=type(exc).__name__)