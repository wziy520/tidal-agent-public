"""Durable file-backed notifier state (preferences, in-app, dead letters).

Production assembly previously used in-memory stores, so a restart silently
lost user preferences and the dead-letter evidence of failed notifications.
These adapters persist atomically (temp file + fsync + replace) under a
mounted ``state_dir``; multi-replica deployments should mount shared storage
or replace them with a PostgreSQL adapter behind the same Protocols.
"""

from __future__ import annotations

import contextlib
import copy
import json
import os
import tempfile
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from services.notifier.models import DeadLetterEntry, InAppNotification
from tidal.adapters.filelock import file_lock
from tidal.distribution import NotificationPreference
from tidal.errors import ValidationError

_FILE_LOCK_TIMEOUT_S = 10.0


class _JsonFile:
    """JSON document with cross-process read-modify-write under ``flock``.

    State is never cached: every read re-reads the file while holding the
    shared-volume lock, so two replicas cannot overwrite each other's entries.
    """

    def __init__(self, path: str | Path, default: Any) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._default = default

    def _load(self) -> Any:
        if not self._path.exists():
            return copy.deepcopy(self._default)
        try:
            return json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValidationError(
                f"notifier state file is corrupt: {self._path}"
            ) from exc

    def _write(self, data: Any) -> None:
        descriptor, temp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=".notifier-", suffix=".json"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True, default=str)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_name, 0o600)
            os.replace(temp_name, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise

    def read(self) -> Any:
        with file_lock(self._path, timeout_s=_FILE_LOCK_TIMEOUT_S):
            return self._load()

    def update(self, mutator: Callable[[Any], None]) -> Any:
        with file_lock(self._path, timeout_s=_FILE_LOCK_TIMEOUT_S):
            data = self._load()
            mutator(data)
            self._write(data)
            return data


class FilePreferenceStore:
    def __init__(self, path: str | Path) -> None:
        self._store = _JsonFile(path, {})

    async def get(self, uid: str) -> NotificationPreference | None:
        raw = self._store.read().get(uid)
        return None if raw is None else NotificationPreference.model_validate(raw)

    async def save(self, preference: NotificationPreference) -> None:
        self._store.update(
            lambda data: data.__setitem__(
                preference.uid, preference.model_dump(mode="json")
            )
        )


class FileInAppStore:
    def __init__(self, path: str | Path) -> None:
        self._store = _JsonFile(path, [])

    async def append(self, notification: InAppNotification) -> None:
        self._store.update(
            lambda data: data.append(_notification_dict(notification))
        )

    async def list(self, uid: str | None = None) -> list[InAppNotification]:
        return [
            InAppNotification(
                **{**item, "created_at": _parse_dt(item.get("created_at"))}
            )
            for item in self._store.read()
            if uid is None or item.get("uid") == uid
        ]


class FileDeadLetterQueue:
    def __init__(self, path: str | Path) -> None:
        self._store = _JsonFile(path, [])

    async def append(self, entry: DeadLetterEntry) -> None:
        self._store.update(lambda data: data.append(_dead_letter_dict(entry)))

    async def list(self, uid: str | None = None) -> list[DeadLetterEntry]:
        return [
            DeadLetterEntry(
                **{**item, "created_at": _parse_dt(item.get("created_at"))}
            )
            for item in self._store.read()
            if uid is None or item.get("uid") == uid
        ]


def _parse_dt(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            return None
    return value


def _notification_dict(item: InAppNotification) -> dict[str, Any]:
    return {
        "id": item.id,
        "uid": item.uid,
        "event": item.event,
        "payload": dict(item.payload),
        "created_at": item.created_at,
    }


def _dead_letter_dict(item: DeadLetterEntry) -> dict[str, Any]:
    return {
        "uid": item.uid,
        "event": item.event,
        "channel": item.channel,
        "attempts": item.attempts,
        "error": item.error,
        "payload": dict(item.payload),
        "created_at": item.created_at,
    }


__all__ = [
    "FileDeadLetterQueue",
    "FileInAppStore",
    "FilePreferenceStore",
]