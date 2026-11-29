"""Console file uploads to the tenant artifact prefix.

Production uses the S3-compatible endpoint when credentials are configured.
Development/tests without object storage keep the bytes in the cache so the
returned ``s3://`` URI is at least stable and tenant-scoped; the URI always
matches the ``s3://tidal-artifacts/<tenant>/...`` prefix accepted by task
submission validation.
"""

from __future__ import annotations

import base64
import re
import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

from services.apiserver.repository.protocols import CachePort
from services.apiserver.settings import APISettings
from tidal.adapters.s3 import S3CheckpointStore
from tidal.errors import ValidationError

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
UPLOAD_CACHE_PREFIX = "upload:"


def safe_filename(raw: str | None) -> str:
    name = (raw or "upload.bin").replace("\\", "/").rsplit("/", 1)[-1]
    name = _SAFE_NAME.sub("_", name).strip("._") or "upload.bin"
    return name[:128]


def build_store(settings: APISettings) -> S3CheckpointStore | None:
    if not settings.s3_access_key or not settings.s3_secret_key:
        return None
    return S3CheckpointStore(
        settings.s3_endpoint,
        settings.s3_bucket,
        access_key=settings.s3_access_key,
        secret_key=settings.s3_secret_key,
        region=settings.s3_region,
    )


class UploadService:
    def __init__(
        self,
        settings: APISettings,
        cache: CachePort,
        clock: Callable[[], datetime],
        store: S3CheckpointStore | None = None,
    ) -> None:
        self._settings = settings
        self._cache = cache
        self._clock = clock
        self._store = store

    @property
    def max_bytes(self) -> int:
        return self._settings.upload_max_bytes

    async def save(self, *, tenant_id: str, filename: str | None, content: bytes) -> dict[str, Any]:
        if not content:
            raise ValidationError("uploaded file is empty")
        if len(content) > self._settings.upload_max_bytes:
            raise ValidationError("uploaded file exceeds the maximum size")
        name = safe_filename(filename)
        upload_id = uuid.uuid4().hex
        key = f"{tenant_id}/uploads/{upload_id}/{name}"
        if self._store is not None:
            uri = await self._store.put_object(key, content)
        else:
            if len(content) > self._settings.upload_memory_max_bytes:
                raise ValidationError(
                    "object storage is not configured for files of this size"
                )
            await self._cache.set_json(
                f"{UPLOAD_CACHE_PREFIX}{upload_id}",
                {
                    "key": key,
                    "name": name,
                    "size": len(content),
                    "content_b64": base64.b64encode(content).decode("ascii"),
                },
                ttl_s=86_400,
            )
            uri = f"s3://{self._settings.s3_bucket}/{key}"
        return {"uri": uri}