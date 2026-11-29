"""Prefix-bound presigned URL issuance (spec 02 section 8.2, Q-009)."""

from __future__ import annotations

import re
from typing import Protocol

from services.runner.models import PresignRequest, PresignResponse
from tidal.errors import ValidationError

_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class Presigner(Protocol):
    async def presign_put(self, key: str, size: int, ttl_s: int) -> str: ...

    async def presign_get(self, key: str, ttl_s: int) -> str: ...


class PresignService:
    """Only signs keys inside ``<bucket>/<tenant-prefix>/<tenant>/<task>/``."""

    def __init__(
        self,
        signer: Presigner,
        *,
        bucket: str = "tidal-artifacts",
        tenant_prefix: str = "tenants",
        ttl_s: int = 900,
        max_file_bytes: int = 200 * 1024 * 1024,
        max_total_bytes: int = 20 * 1024**3,
    ) -> None:
        self._signer = signer
        self._bucket = bucket
        self._tenant_prefix = tenant_prefix.strip("/")
        self._ttl_s = ttl_s
        self._max_file_bytes = max_file_bytes
        self._max_total_bytes = max_total_bytes

    def normalize_key(self, tenant_id: str, task_id: str, key: str) -> str:
        raw = key.strip()
        if not raw or raw.startswith("/") or "\\" in raw:
            raise ValidationError("invalid object key")
        if raw.startswith("s3://"):
            raw = raw.removeprefix("s3://")
        scoped = (
            f"{self._tenant_prefix}/{tenant_id}"
            if self._tenant_prefix
            else tenant_id
        )
        prefix = f"{self._bucket}/{scoped}/{task_id}/"
        full = raw if raw.startswith(f"{self._bucket}/") else f"{prefix}{raw}"
        if not full.startswith(prefix):
            raise ValidationError("object key escapes tenant/task prefix")
        relative = full[len(prefix) :]
        segments = relative.split("/")
        if ".." in segments or "." in segments:
            raise ValidationError("object key contains traversal")
        if len(segments) < 2 or not all(_SEGMENT.match(seg) for seg in segments):
            raise ValidationError("object key is not a valid relative path")
        return full

    async def presign(self, request: PresignRequest) -> PresignResponse:
        if request.size > self._max_file_bytes:
            raise ValidationError("artifact exceeds single-file limit")
        if request.size > self._max_total_bytes:
            raise ValidationError("artifact exceeds task total limit")
        key = self.normalize_key(request.tenant_id, request.task_id, request.key)
        if request.method == "GET":
            url = await self._signer.presign_get(key, self._ttl_s)
        else:
            url = await self._signer.presign_put(key, request.size, self._ttl_s)
        return PresignResponse(url=url, key=key, expires_in=self._ttl_s)