"""Notification service payload projection (no task params/secrets)."""

from __future__ import annotations

import pytest

from services.notifier.preferences import MemoryPreferenceStore
from services.notifier.service import (
    NotifierService,
    distribution_payload,
    task_payload,
)
from tidal.distribution import DistributionTarget, NotificationPreference
from tidal.models import Task, TaskType
from tidal.statemachine import TaskState

from .conftest import NOW


class FakeDispatcher:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    async def notify(self, uid: str, event: str, payload: dict) -> bool:
        self.calls.append((uid, event, dict(payload)))
        return True


def make_task(**overrides) -> Task:
    data = {
        "id": "t" * 32,
        "tenant_id": "tenant-1",
        "owner_uid": "u-1",
        "task_type": TaskType.CODE_DEV,
        "title": "Fix bug",
        "params": {"prompt": "sunshine-secret", "distribution": []},
        "state": TaskState.SUCCEEDED,
        "result_uri": "s3://results/t",
        "created_at": NOW,
        "updated_at": NOW,
        "finished_at": NOW,
    }
    data.update(overrides)
    return Task(**data)


def test_task_payload_never_leaks_params():
    payload = task_payload(make_task())
    assert payload["task_id"] == "t" * 32
    assert payload["state"] == "SUCCEEDED"
    assert "sunshine-secret" not in repr(payload)
    assert "params" not in payload


def test_distribution_payload_is_projected():
    from tidal.distribution import DistributionRecord

    record = DistributionRecord(
        id="d" * 32,
        task_id="t" * 32,
        owner_uid="u-1",
        target=DistributionTarget(kind="console"),
        state="failed",
        attempts=2,
        error="boom",
        created_at=NOW,
        updated_at=NOW,
    )
    payload = distribution_payload(record)
    assert payload == {
        "distribution_id": "d" * 32,
        "task_id": "t" * 32,
        "kind": "console",
        "state": "failed",
        "result_ref": None,
        "error": "boom",
    }


@pytest.mark.asyncio
async def test_notify_task_event_routes_to_owner():
    dispatcher = FakeDispatcher()
    service = NotifierService(dispatcher, MemoryPreferenceStore())
    task = make_task()
    assert await service.notify_task_event(task, "task.succeeded")
    assert dispatcher.calls[0][0] == "u-1"
    assert dispatcher.calls[0][1] == "task.succeeded"


@pytest.mark.asyncio
async def test_preference_get_default_and_update():
    store = MemoryPreferenceStore()
    service = NotifierService(FakeDispatcher(), store)
    default = await service.get_preference("u-9")
    assert default.uid == "u-9" and default.channels == ["inapp"]
    saved = await service.update_preference(
        NotificationPreference(uid="u-9", channels=["inapp"], events=["task.*"])
    )
    assert saved.uid == "u-9"
    assert (await service.get_preference("u-9")).events == ["task.*"]
    assert await service.ready() is True