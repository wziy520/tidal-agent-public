"""Artifact uploads with prefix/size guards and a final manifest."""

from __future__ import annotations

import re
from collections.abc import Callable
from datetime import UTC, datetime

from tidal_runtime.canonical import canonical_bytes, sha256_hex
from tidal_runtime.clients.objects import ObjectStore, validate_key
from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.base import ArtifactRef

NAME_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MANIFEST_NAME = "artifacts/manifest.json"


def validate_name(name: str) -> str:
    if not name or name.startswith("/") or "\\" in name:
        raise FatalError("invalid_artifact_name")
    segments = name.split("/")
    if ".." in segments or "." in segments or not all(
        NAME_SEGMENT.match(segment) for segment in segments
    ):
        raise FatalError("invalid_artifact_name")
    return name


class ArtifactStore:
    """Writes under ``artifacts/<name>`` and enforces task-wide limits."""

    def __init__(
        self,
        store: ObjectStore,
        *,
        task_id: str,
        tenant_id: str,
        max_file_bytes: int = 200 * 1024 * 1024,
        max_total_bytes: int = 20 * 1024**3,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self._store = store
        self._task_id = task_id
        self._tenant_id = tenant_id
        self._max_file_bytes = max_file_bytes
        self._max_total_bytes = max_total_bytes
        self._clock = clock or (lambda: datetime.now(UTC))
        self.files: list[ArtifactRef] = []

    async def put(self, name: str, data: bytes) -> str:
        validate_name(name)
        if len(data) > self._max_file_bytes:
            raise FatalError("artifact_too_large")
        total = sum(ref.size for ref in self.files) + len(data)
        if total > self._max_total_bytes:
            raise FatalError("artifact_total_too_large")
        key = f"artifacts/{name}"
        validate_key(key)
        uri = await self._store.put(key, data)
        self.files.append(
            ArtifactRef(
                name=name, uri=uri, size=len(data), sha256=sha256_hex(data)
            )
        )
        return uri

    def ref(self, name: str) -> ArtifactRef | None:
        for ref in self.files:
            if ref.name == name:
                return ref
        return None

    async def write_manifest(self, handler: str) -> str:
        canonic = sorted(self.files, key=lambda ref: ref.name)
        payload = {
            "task_id": self._task_id,
            "tenant_id": self._tenant_id,
            "handler": handler,
            "files": [
                {
                    "name": ref.name,
                    "uri": ref.uri,
                    "size": ref.size,
                    "sha256": ref.sha256,
                }
                for ref in canonic
            ],
            "created_at": self._clock().isoformat(),
        }
        return await self._store.put(MANIFEST_NAME, canonical_bytes(payload))