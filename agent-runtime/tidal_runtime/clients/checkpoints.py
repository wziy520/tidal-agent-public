"""Two-step atomic checkpoint writes and tolerant recovery (spec 02 section 6).

Write order is always immutable ``step-NNNN.json`` first, then the
``latest.json`` pointer.  Readers verify the pointer's sha256; on any mismatch
they walk back at most ``fallback_limit`` steps before declaring corruption.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from tidal_runtime.canonical import canonical_bytes, sha256_hex
from tidal_runtime.clients.objects import ObjectStore
from tidal_runtime.errors import (
    CheckpointCorrupt,
    CheckpointIncompatible,
    ObjectNotFound,
)

STEP_PREFIX = "checkpoints/step-"
LATEST_KEY = "checkpoints/latest.json"
_STEP_RE = re.compile(r"^checkpoints/step-(\d{4,})\.json$")
DEFAULT_HANDLER_VERSION = "1.0.0"


@dataclass(frozen=True)
class Checkpoint:
    task_id: str
    step: int
    data: dict[str, Any]
    handler: str
    handler_version: str
    input_hash: str
    uri: str
    sha256: str
    created_at: datetime


@dataclass(frozen=True)
class _StepRecord:
    key: str
    payload: dict[str, Any]
    raw: bytes
    sha256: str


def _step_key(step: int) -> str:
    return f"{STEP_PREFIX}{step:04d}.json"


class CheckpointManager:
    def __init__(
        self,
        store: ObjectStore,
        task_id: str,
        *,
        clock: Callable[[], datetime] | None = None,
        fallback_limit: int = 3,
    ) -> None:
        self._store = store
        self._task_id = task_id
        self._clock = clock or (lambda: datetime.now(UTC))
        self._fallback_limit = fallback_limit

    async def save(self, step: int, blob: dict[str, Any]) -> str:
        if step < 0:
            raise ValueError("step must be >= 0")
        now = self._clock()
        payload = {
            **blob,
            "task_id": self._task_id,
            "step": step,
            "created_at": now.isoformat(),
        }
        raw = canonical_bytes(payload)
        digest = sha256_hex(raw)
        uri = await self._store.put(_step_key(step), raw)
        latest = {
            "task_id": self._task_id,
            "step": step,
            "uri": uri,
            "sha256": digest,
            "handler": payload.get("handler", ""),
            "handler_version": payload.get("handler_version", DEFAULT_HANDLER_VERSION),
            "input_hash": payload.get("input_hash", ""),
            "created_at": now.isoformat(),
        }
        await self._store.put(LATEST_KEY, canonical_bytes(latest))
        return uri

    async def load_latest(
        self,
        *,
        expected_input_hash: str | None = None,
        expected_handler: str | None = None,
        expected_handler_version: str | None = None,
    ) -> Checkpoint | None:
        pointer = await self._read_pointer()
        if pointer is not None:
            record = await self._load_step(
                int(pointer["step"]), expected_sha=pointer.get("sha256")
            )
            if record is not None:
                return self._build(record, pointer, expected_input_hash,
                                   expected_handler, expected_handler_version)
        steps = await self._step_numbers()
        if not steps:
            if pointer is not None:
                raise CheckpointCorrupt("latest pointer with no step files")
            return None
        tried = 0
        for number in sorted(steps, reverse=True):
            if tried >= self._fallback_limit:
                break
            if pointer is not None and number == int(pointer["step"]):
                continue
            tried += 1
            record = await self._load_step(number, expected_sha=None)
            if record is not None:
                return self._build(record, record.payload, expected_input_hash,
                                   expected_handler, expected_handler_version)
        raise CheckpointCorrupt("no readable checkpoint within fallback limit")

    async def _read_pointer(self) -> dict[str, Any] | None:
        try:
            raw = await self._store.get(LATEST_KEY)
        except ObjectNotFound:
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict) or not isinstance(payload.get("step"), int):
            return None
        return payload

    async def _load_step(
        self, step: int, expected_sha: str | None
    ) -> _StepRecord | None:
        key = _step_key(step)
        try:
            raw = await self._store.get(key)
        except ObjectNotFound:
            return None
        digest = sha256_hex(raw)
        if expected_sha is not None and digest != expected_sha:
            return None
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return None
        if not isinstance(payload, dict) or payload.get("step") != step:
            return None
        return _StepRecord(key=key, payload=payload, raw=raw, sha256=digest)

    async def _step_numbers(self) -> list[int]:
        keys = await self._store.list_keys(STEP_PREFIX)
        numbers: list[int] = []
        for key in keys:
            match = _STEP_RE.match(key)
            if match:
                numbers.append(int(match.group(1)))
        return numbers

    def _build(
        self,
        record: _StepRecord,
        pointer: dict[str, Any],
        expected_input_hash: str | None,
        expected_handler: str | None,
        expected_handler_version: str | None,
    ) -> Checkpoint:
        payload = record.payload
        handler = str(payload.get("handler", pointer.get("handler", "")))
        version = str(
            payload.get("handler_version", pointer.get("handler_version", ""))
        )
        input_hash = str(payload.get("input_hash", pointer.get("input_hash", "")))
        if expected_input_hash is not None and input_hash != expected_input_hash:
            raise CheckpointIncompatible("input_hash mismatch")
        if expected_handler is not None and handler != expected_handler:
            raise CheckpointIncompatible("handler mismatch")
        if (
            expected_handler_version is not None
            and version != expected_handler_version
        ):
            raise CheckpointIncompatible("handler_version mismatch")
        created_at = payload.get("created_at") or pointer.get("created_at")
        return Checkpoint(
            task_id=self._task_id,
            step=int(payload["step"]),
            data={key: value for key, value in payload.items()
                  if key not in ("task_id", "step", "created_at")},
            handler=handler,
            handler_version=version,
            input_hash=input_hash,
            uri=str(pointer.get("uri", record.key)),
            sha256=record.sha256,
            created_at=datetime.fromisoformat(str(created_at)),
        )