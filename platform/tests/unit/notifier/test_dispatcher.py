"""Dispatcher routing, retries and dead-letter behaviour."""

from __future__ import annotations

import pytest

from services.notifier.channels import Channel
from services.notifier.deadletter import MemoryDeadLetterQueue
from services.notifier.dispatcher import NotificationDispatcher
from services.notifier.preferences import MemoryPreferenceStore
from tidal.distribution import NotificationPreference

from .conftest import RecordingChannel, RecordingMetrics


async def no_sleep(seconds: float) -> None:
    return None


def build(
    channels: dict[str, Channel],
    *,
    prefs: list[NotificationPreference] | None = None,
    metrics: RecordingMetrics | None = None,
    max_attempts: int = 3,
):
    preferences = MemoryPreferenceStore()
    deadletter = MemoryDeadLetterQueue()
    dispatcher = NotificationDispatcher(
        preferences,
        channels,
        deadletter,
        max_attempts=max_attempts,
        sleep=no_sleep,
        metrics=metrics,
    )
    return dispatcher, preferences, deadletter


@pytest.mark.asyncio
async def test_routes_only_to_preferred_channels(metrics):
    inapp = RecordingChannel("inapp")
    email = RecordingChannel("email")
    im = RecordingChannel("im")
    dispatcher, prefs, _ = build(
        {"inapp": inapp, "email": email, "im": im}, metrics=metrics
    )
    await prefs.save(
        NotificationPreference(uid="u-1", channels=["email"], email="u@example.com")
    )
    await dispatcher.notify("u-1", "task.succeeded", {"task_id": "t"})
    assert email.calls and not inapp.calls and not im.calls
    assert ("notification:email", "delivered") in metrics.events


@pytest.mark.asyncio
async def test_default_preference_is_inapp_for_all_events():
    inapp = RecordingChannel("inapp")
    dispatcher, _, _ = build({"inapp": inapp})
    await dispatcher.notify("u-1", "anything.happened", {"a": 1})
    assert inapp.calls[0][0] == "u-1"


@pytest.mark.asyncio
async def test_event_filter_skips_unsubscribed_events():
    inapp = RecordingChannel("inapp")
    dispatcher, prefs, _ = build({"inapp": inapp})
    await prefs.save(
        NotificationPreference(uid="u-1", channels=["inapp"], events=["task.*"])
    )
    await dispatcher.notify("u-1", "distribution.delivered", {})
    assert inapp.calls == []
    await dispatcher.notify("u-1", "task.succeeded", {})
    assert len(inapp.calls) == 1


@pytest.mark.asyncio
async def test_channel_retries_then_succeeds(metrics):
    flaky = RecordingChannel("inapp", failures=2)
    dispatcher, _, deadletter = build({"inapp": flaky}, metrics=metrics)
    await dispatcher.notify("u-1", "e", {})
    assert len(flaky.calls) == 3
    assert await deadletter.list() == []
    assert ("retry", "inapp") in metrics.events
    assert ("notification:inapp", "delivered") in metrics.events


@pytest.mark.asyncio
async def test_channel_exhaustion_writes_deadletter_and_continues(metrics):
    failing = RecordingChannel("im", failures=99)
    working = RecordingChannel("inapp")
    dispatcher, prefs, deadletter = build(
        {"im": failing, "inapp": working}, metrics=metrics, max_attempts=2
    )
    await prefs.save(
        NotificationPreference(
            uid="u-1",
            channels=["im", "inapp"],
            im_webhook="https://hooks.example.com/im",
        )
    )
    result = await dispatcher.notify("u-1", "task.failed", {"task_id": "t"})
    assert result is False
    assert len(failing.calls) == 2
    assert len(working.calls) == 1
    entries = await deadletter.list("u-1")
    assert len(entries) == 1
    assert entries[0].channel == "im"
    assert entries[0].attempts == 2
    assert ("deadletter", "im") in metrics.events


@pytest.mark.asyncio
async def test_notify_never_raises_for_channel_errors():
    failing = RecordingChannel("inapp", failures=99, error=RuntimeError("boom"))
    dispatcher, _, deadletter = build({"inapp": failing}, max_attempts=1)
    assert await dispatcher.notify("u-1", "e", {}) is False
    assert len(await deadletter.list()) == 1


@pytest.mark.asyncio
async def test_deadletter_isolated_by_uid():
    failing = RecordingChannel("inapp", failures=99)
    dispatcher, _, deadletter = build({"inapp": failing}, max_attempts=1)
    await dispatcher.notify("u-1", "e", {})
    await dispatcher.notify("u-2", "e", {})
    assert len(await deadletter.list("u-1")) == 1
    assert len(await deadletter.list("u-2")) == 1
    assert len(await deadletter.list()) == 2