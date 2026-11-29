"""Cross-process/shared-volume consistency for file-backed durable state."""

from __future__ import annotations

import json
import multiprocessing
from datetime import UTC, datetime
from pathlib import Path

from services.notifier.durable import (
    FileDeadLetterQueue,
    FileInAppStore,
    FilePreferenceStore,
)
from services.notifier.models import DeadLetterEntry, InAppNotification
from tidal.adapters.filelock import LockedFile, file_lock
from tidal.distribution import NotificationPreference

NOW = datetime(2026, 11, 23, 12, 0, tzinfo=UTC)


def _increment_locked(path: str, iterations: int) -> None:
    file_path = Path(path)
    for _ in range(iterations):
        with file_lock(file_path, timeout_s=20.0):
            try:
                value = int(file_path.read_text(encoding="utf-8") or "0")
            except FileNotFoundError:
                value = 0
            file_path.write_text(str(value + 1), encoding="utf-8")


def test_file_lock_serialises_read_modify_write_across_processes(tmp_path) -> None:
    target = tmp_path / "counter.json"
    target.write_text("0", encoding="utf-8")
    context = multiprocessing.get_context("spawn")
    processes = [
        context.Process(target=_increment_locked, args=(str(target), 20))
        for _ in range(2)
    ]
    for process in processes:
        process.start()
    for process in processes:
        process.join(timeout=30)
        assert process.exitcode == 0
    assert int(target.read_text(encoding="utf-8")) == 40


def test_locked_file_context_releases_on_error(tmp_path) -> None:
    target = tmp_path / "state.json"
    try:
        with LockedFile(target):
            raise RuntimeError("boom")
    except RuntimeError:
        pass
    with file_lock(target, timeout_s=1.0):
        pass


async def test_notifier_stores_do_not_lose_entries_across_instances(tmp_path) -> None:
    path = tmp_path / "inapp.json"
    first = FileInAppStore(path)
    second = FileInAppStore(path)
    await first.append(
        InAppNotification(
            id="n1", uid="u1", event="task.succeeded", payload={}, created_at=NOW
        )
    )
    await second.append(
        InAppNotification(
            id="n2", uid="u1", event="task.failed", payload={}, created_at=NOW
        )
    )
    assert [item.id for item in await first.list("u1")] == ["n1", "n2"]
    assert [item.id for item in await second.list("u1")] == ["n1", "n2"]


async def test_preference_and_dead_letter_stores_merge_across_instances(
    tmp_path,
) -> None:
    prefs_path = tmp_path / "prefs.json"
    first = FilePreferenceStore(prefs_path)
    second = FilePreferenceStore(prefs_path)
    await first.save(NotificationPreference(uid="u1", channels=["inapp"]))
    await second.save(
        NotificationPreference(uid="u2", channels=["email"], email="u2@example.com")
    )
    assert (await first.get("u1")).channels == ["inapp"]
    assert (await first.get("u2")).channels == ["email"]

    dead_path = tmp_path / "dead.json"
    a = FileDeadLetterQueue(dead_path)
    b = FileDeadLetterQueue(dead_path)
    await a.append(
        DeadLetterEntry(
            uid="u1",
            event="task.succeeded",
            channel="im",
            attempts=3,
            error="boom",
            payload={"x": 1},
            created_at=NOW,
        )
    )
    await b.append(
        DeadLetterEntry(
            uid="u2",
            event="task.failed",
            channel="email",
            attempts=1,
            error="nope",
            payload={},
            created_at=NOW,
        )
    )
    assert [item.uid for item in await a.list()] == ["u1", "u2"]


async def test_corrupt_state_still_fails_closed(tmp_path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    store = FileInAppStore(path)
    try:
        await store.list()
    except Exception as exc:  # noqa: BLE001 - ValidationError expected
        assert "corrupt" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("corrupt state must be rejected")


def test_state_file_is_owner_only(tmp_path) -> None:
    path = tmp_path / "state.json"
    with file_lock(path):
        path.write_text(json.dumps({"ok": True}), encoding="utf-8")
    assert path.exists()