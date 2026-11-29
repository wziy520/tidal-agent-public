"""Notification preference and internal notification schemas."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from tidal.distribution import NotificationPreference
from tidal.statemachine import TaskState

NotificationChannel = Literal["im", "email", "inapp"]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class NotificationPreferenceUpdate(_Strict):
    channels: list[NotificationChannel] = Field(
        default_factory=lambda: ["inapp"], max_length=3
    )
    events: list[str] = Field(default_factory=list, max_length=50)
    im_webhook: str | None = Field(default=None, max_length=2000)
    email: str | None = Field(default=None, max_length=320)


class NotificationPreferenceRead(_Strict):
    uid: str
    channels: list[NotificationChannel]
    events: list[str]
    im_webhook: str | None = None
    email: str | None = None


class NotifyRequest(_Strict):
    uid: str = Field(min_length=1, max_length=128)
    event: str = Field(min_length=1, max_length=128)
    payload: dict = Field(default_factory=dict)


class TaskEventNotifyRequest(_Strict):
    task_id: str = Field(min_length=1, max_length=64)
    from_state: TaskState | None = None
    to_state: TaskState
    reason: str = Field(default="", max_length=500)
    actor: str = Field(default="system", max_length=128)


def preference_to_read(preference: NotificationPreference) -> NotificationPreferenceRead:
    return NotificationPreferenceRead(
        uid=preference.uid,
        channels=list(preference.channels),
        events=list(preference.events),
        im_webhook=preference.im_webhook,
        email=preference.email,
    )