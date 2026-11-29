"""Durable plan-preview storage (survives restart / replica hand-off)."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import tempfile
from pathlib import Path

from tidal.changeset import PlanPreview
from tidal.errors import ValidationError


class FilePreviewStore:
    """Atomic JSON preview store shared by every replica with the same volume."""

    def __init__(self, path: str | Path) -> None:
        self._path = Path(path).expanduser()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()
        self._items: dict[str, PlanPreview] = self._load()

    def _load(self) -> dict[str, PlanPreview]:
        if not self._path.exists():
            return {}
        try:
            document = json.loads(self._path.read_text(encoding="utf-8"))
            return {
                str(key): PlanPreview.model_validate(value)
                for key, value in document.items()
            }
        except (OSError, ValueError, TypeError) as exc:
            raise ValidationError(
                f"preview state file is corrupt: {self._path}"
            ) from exc

    def _flush(self) -> None:
        payload = {
            key: preview.model_dump(mode="json")
            for key, preview in self._items.items()
        }
        descriptor, temp_name = tempfile.mkstemp(
            dir=self._path.parent, prefix=".previews-", suffix=".json"
        )
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, self._path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(temp_name)
            raise

    async def save_preview(self, preview: PlanPreview) -> None:
        async with self._lock:
            self._items[preview.plan_id] = preview
            self._flush()

    async def get_preview(self, plan_id: str) -> PlanPreview | None:
        async with self._lock:
            return self._items.get(plan_id)

    async def delete_preview(self, plan_id: str) -> None:
        async with self._lock:
            if self._items.pop(plan_id, None) is not None:
                self._flush()


__all__ = ["FilePreviewStore"]