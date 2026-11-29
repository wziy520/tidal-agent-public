"""Regression tests for the 2026-11-23 gateway logic audit (notifier)."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
import pytest

from services.notifier.channels import ImWebhookChannel
from services.notifier.dispatcher import NotificationDispatcher, safe_dead_letter_payload
from services.notifier.durable import (
    FileDeadLetterQueue,
    FileInAppStore,
    FilePreferenceStore,
)
from services.notifier.models import DeadLetterEntry, InAppNotification
from tidal.distribution import NotificationPreference

from .conftest import RecordingChannel
from .test_dispatcher import build as build_dispatcher


async def _no_sleep(_seconds: float) -> None:
    return None


# --- P2-18: IM webhook ignores environment proxies and redirects -----------


def test_im_webhook_client_is_isolated_from_environment_proxies():
    channel = ImWebhookChannel(
        host_allowlist=("hooks.example.com",),
        transport=httpx.MockTransport(lambda _request: httpx.Response(204)),
    )
    assert channel._client.trust_env is False
    assert channel._client.follow_redirects is False


# --- P3-11: dead letters only retain projected fields ---------------------


def test_dead_letter_payload_is_whitelisted_and_bounded():
    payload = {
        "task_id": "t-1",
        "result_ref": "s3://x",
        "api_key": "sk-secret",
        "authorization": "Bearer secret",
        "nested": {"secret": "x"},
        "error": "y" * 2000,
    }
    safe = safe_dead_letter_payload(payload)
    assert safe["task_id"] == "t-1"
    assert safe["result_ref"] == "s3://x"
    assert "api_key" not in safe
    assert "authorization" not in safe
    assert "nested" not in safe
    assert len(safe["error"]) == 512


@pytest.mark.asyncio
async def test_dead_letter_queue_never_stores_unprojected_secrets():
    dispatcher, _prefs, deadletter = build_dispatcher(
        {"im": RecordingChannel("im", failures=99)}, max_attempts=1
    )
    await dispatcher.notify(
        "u-1", "task.failed", {"task_id": "t", "api_key": "sk-secret"}
    )
    entries = await deadletter.list("u-1")
    assert entries[0].payload == {"task_id": "t"}
    assert "sk-secret" not in str(entries[0].payload)


# --- P3-10: notifier state is durable across restarts ---------------------


@pytest.mark.asyncio
async def test_preferences_inapp_and_deadletters_survive_restart(tmp_path):
    prefs_path = tmp_path / "prefs.json"
    inapp_path = tmp_path / "inapp.json"
    dead_path = tmp_path / "dead.json"

    prefs = FilePreferenceStore(prefs_path)
    await prefs.save(NotificationPreference(uid="u-1", channels=["inapp"]))

    inapp = FileInAppStore(inapp_path)
    await inapp.append(
        InAppNotification(
            id="n-1",
            uid="u-1",
            event="task.succeeded",
            payload={"task_id": "t"},
            created_at=datetime(2026, 11, 22, 12, 0, tzinfo=UTC),
        )
    )

    dead = FileDeadLetterQueue(dead_path)
    await dead.append(
        DeadLetterEntry(
            uid="u-1",
            event="task.failed",
            channel="im",
            attempts=3,
            error="down",
            payload={"task_id": "t"},
            created_at=datetime(2026, 11, 22, 12, 0, tzinfo=UTC),
        )
    )

    # New instances simulate a process restart.
    assert (await FilePreferenceStore(prefs_path).get("u-1")).channels == ["inapp"]
    stored = await FileInAppStore(inapp_path).list("u-1")
    assert stored[0].event == "task.succeeded"
    assert stored[0].created_at == datetime(2026, 11, 22, 12, 0, tzinfo=UTC)
    letters = await FileDeadLetterQueue(dead_path).list("u-1")
    assert letters[0].payload == {"task_id": "t"}
    assert letters[0].created_at == datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_dispatcher_uses_durable_store_end_to_end(tmp_path):
    failing = RecordingChannel("inapp", failures=99)
    prefs = FilePreferenceStore(tmp_path / "p.json")
    dead = FileDeadLetterQueue(tmp_path / "d.json")
    dispatcher = NotificationDispatcher(
        prefs,
        {"inapp": failing},
        dead,
        max_attempts=1,
        sleep=_no_sleep,
    )
    assert await dispatcher.notify("u-1", "e", {"task_id": "t"}) is False
    reopened = await FileDeadLetterQueue(tmp_path / "d.json").list("u-1")
    assert len(reopened) == 1