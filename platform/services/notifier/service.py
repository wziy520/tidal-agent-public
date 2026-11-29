"""Notifier service facade and safe payload projection."""

from __future__ import annotations

from typing import Any

from services.notifier.dispatcher import NotificationDispatcher
from services.notifier.preferences import PreferenceStore
from tidal.distribution import DistributionRecord, NotificationPreference
from tidal.models import Task


def task_payload(task: Task) -> dict[str, Any]:
    """Project a task onto fields safe for outbound notifications."""

    return {
        "task_id": task.id,
        "title": task.title,
        "state": task.state.value,
        "result_uri": task.result_uri,
        "error": task.error,
    }


def distribution_payload(record: DistributionRecord) -> dict[str, Any]:
    return {
        "distribution_id": record.id,
        "task_id": record.task_id,
        "kind": record.target.kind,
        "state": record.state,
        "result_ref": record.result_ref,
        "error": record.error,
    }


class NotifierService:
    def __init__(
        self, dispatcher: NotificationDispatcher, preferences: PreferenceStore
    ) -> None:
        self._dispatcher = dispatcher
        self._preferences = preferences

    async def notify(
        self, uid: str, event: str, payload: dict[str, Any]
    ) -> bool:
        return await self._dispatcher.notify(uid, event, payload)

    async def notify_task_event(self, task: Task, event: str) -> bool:
        return await self.notify(task.owner_uid, event, task_payload(task))

    async def notify_distribution(
        self, record: DistributionRecord, event: str
    ) -> bool:
        return await self.notify(
            record.owner_uid, event, distribution_payload(record)
        )

    async def get_preference(self, uid: str) -> NotificationPreference:
        return await self._preferences.get(uid) or NotificationPreference(uid=uid)

    async def update_preference(
        self, preference: NotificationPreference
    ) -> NotificationPreference:
        await self._preferences.save(preference)
        return preference

    async def ready(self) -> bool:
        return True