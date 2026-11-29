"""Artifact manifest verification (spec 02 section 2.6)."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from pydantic import BaseModel, ConfigDict
from pydantic import ValidationError as PydanticValidationError

from tidal.errors import NotFound, UpstreamError
from tidal.models import Task

MANIFEST_ARTIFACT = "manifest.json"


class ReaderLike(Protocol):
    async def get_bytes(self, uri: str) -> bytes: ...


class ArtifactFile(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    uri: str
    size: int
    sha256: str


class ArtifactManifest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    task_id: str
    tenant_id: str
    handler: str
    files: tuple[ArtifactFile, ...] = ()
    created_at: str


class ArtifactCollection(BaseModel):
    model_config = ConfigDict(frozen=True)

    valid: bool
    result_uri: str | None = None
    error: str | None = None
    manifest: ArtifactManifest | None = None


def artifact_root(
    bucket: str, tenant_id: str, task_id: str, tenant_prefix: str = "tenants"
) -> str:
    """Tenant-scoped prefix (Q-009): ``<bucket>/<prefix>/<tenant>/<task>``."""

    scoped = tenant_prefix.strip("/")
    base = f"s3://{bucket}/"
    if scoped:
        base = f"{base}{scoped}/"
    return f"{base}{tenant_id}/{task_id}/artifacts"


class ArtifactCollector:
    """Validates ``artifacts/manifest.json`` after a successful Job."""

    def __init__(
        self,
        reader: ReaderLike,
        *,
        bucket: str,
        tenant_prefix: str = "tenants",
        clock: Callable[[], datetime] | None = None,
        verify_files: bool = True,
    ) -> None:
        self._reader = reader
        self._bucket = bucket
        self._tenant_prefix = tenant_prefix
        self._clock = clock or (lambda: datetime.now(UTC))
        self._verify_files = verify_files

    async def collect(self, task: Task) -> ArtifactCollection:
        root = artifact_root(
            self._bucket, task.tenant_id, task.id, self._tenant_prefix
        )
        manifest_uri = f"{root}/{MANIFEST_ARTIFACT}"
        try:
            raw = await self._reader.get_bytes(manifest_uri)
            manifest = ArtifactManifest.model_validate(json.loads(raw))
            self._validate_manifest(task, manifest, root)
            if self._verify_files:
                await self._verify_all_files(manifest, root)
        except (
            NotFound,
            UpstreamError,
            OSError,
            UnicodeDecodeError,
            ValueError,
            PydanticValidationError,
        ):
            return ArtifactCollection(
                valid=False, error="artifact_manifest_invalid"
            )
        return ArtifactCollection(
            valid=True, result_uri=manifest_uri, manifest=manifest
        )

    def _validate_manifest(
        self, task: Task, manifest: ArtifactManifest, root: str
    ) -> None:
        if manifest.task_id != task.id or manifest.tenant_id != task.tenant_id:
            raise ValueError("manifest identity mismatch")
        prefix = f"{root}/"
        for file in manifest.files:
            if not file.uri.startswith(prefix):
                raise ValueError("artifact uri escapes task prefix")
            if ".." in file.uri or file.uri.startswith("/"):
                raise ValueError("invalid artifact uri")

    async def _verify_all_files(self, manifest: ArtifactManifest, root: str) -> None:
        for file in manifest.files:
            payload = await self._reader.get_bytes(file.uri)
            if len(payload) != file.size:
                raise ValueError(f"size mismatch for {file.name}")
            digest = hashlib.sha256(payload).hexdigest()
            if digest != file.sha256:
                raise ValueError(f"sha256 mismatch for {file.name}")