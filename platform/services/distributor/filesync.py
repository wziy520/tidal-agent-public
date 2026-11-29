"""Tenant-isolated file synchronisation (Q-009)."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import Any, Protocol
from urllib.parse import quote

import httpx

from services.distributor.gitproxy import ResultSource
from tidal.distribution import DistributionTarget, relative_path_segments
from tidal.errors import UpstreamError, ValidationError
from tidal.models import Task

MAX_FILE_BYTES = 8 * 1024 * 1024
_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_segment(value: str, field: str) -> str:
    if not isinstance(value, str) or not _SEGMENT_RE.match(value):
        raise ValidationError(f"invalid {field}")
    return value


class FileStore(Protocol):
    async def put(
        self, *, tenant_id: str, owner_uid: str, path: str, blob: bytes
    ) -> str: ...


class MemoryFileStore:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}

    async def put(
        self, *, tenant_id: str, owner_uid: str, path: str, blob: bytes
    ) -> str:
        key = _key(tenant_id, owner_uid, path)
        if not isinstance(blob, bytes) or len(blob) > MAX_FILE_BYTES:
            raise ValidationError("file exceeds the size limit")
        self.files[key] = blob
        return f"memory://{key}"


PutKey = Callable[[str, bytes], Awaitable[str]]


class ObjectFileStore:
    """Durable object-store adapter (S3-compatible) using a ``put_key`` hook."""

    def __init__(self, put_key: PutKey) -> None:
        self._put_key = put_key

    async def put(
        self, *, tenant_id: str, owner_uid: str, path: str, blob: bytes
    ) -> str:
        key = _key(tenant_id, owner_uid, path)
        if not isinstance(blob, bytes) or len(blob) > MAX_FILE_BYTES:
            raise ValidationError("file exceeds the size limit")
        return await self._put_key(key, blob)


class RemoteFileSync(Protocol):
    async def put(
        self, *, host: str, key: str, blob: bytes, secret: Any
    ) -> str: ...


class HttpFileSync:
    """External FILE_SYNC host adapter: PUT under the tenant/owner namespace."""

    def __init__(
        self,
        *,
        scheme: str = "https",
        timeout_s: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if scheme not in {"http", "https"}:
            raise ValidationError("file sync scheme must be http or https")
        self._scheme = scheme
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            transport=transport,
            timeout=timeout_s,
            trust_env=False,
            follow_redirects=False,
        )

    async def put(
        self, *, host: str, key: str, blob: bytes, secret: Any
    ) -> str:
        if not isinstance(secret, (bytes, bytearray)):
            raise ValidationError("file sync credential must be bytes")
        try:
            token = bytes(secret).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValidationError("file sync credential is not valid UTF-8") from exc
        url = f"{self._scheme}://{host}/{quote(key, safe='/')}"
        try:
            response = await self._client.put(
                url,
                content=blob,
                headers={
                    "authorization": f"Bearer {token}",
                    "content-type": "application/octet-stream",
                },
            )
        except httpx.HTTPError as exc:
            raise UpstreamError("file sync upload failed") from exc
        if response.status_code >= 300:
            raise UpstreamError(
                f"file sync upload failed with status {response.status_code}"
            )
        return url

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _key(tenant_id: str, owner_uid: str, path: str) -> str:
    tenant = _validate_segment(tenant_id, "tenant_id")
    owner = _validate_segment(owner_uid, "owner_uid")
    segments = relative_path_segments(path)
    return f"tenants/{tenant}/users/{owner}/{'/'.join(segments)}"


def enforce_task_prefix(task: Task, path_prefix: str) -> tuple[str, ...]:
    """Reject prefixes that try to escape the task's tenant/owner namespace.

    Storage already prefixes ``tenants/<tenant>/users/<owner>``; this guard
    stops a user from *also* writing ``tenants/<other>`` or ``users/<other>``
    inside their own subtree (defence in depth, Spec 12 §3).
    """

    segments = relative_path_segments(path_prefix)
    for index, segment in enumerate(segments):
        if segment == "tenants":
            target = segments[index + 1] if index + 1 < len(segments) else None
            if target != task.tenant_id:
                raise ValidationError("cross-tenant file prefix is not allowed")
        if segment == "users":
            target = segments[index + 1] if index + 1 < len(segments) else None
            if target != task.owner_uid:
                raise ValidationError("cross-owner file prefix is not allowed")
    return segments


class FileSyncExecutor:
    def __init__(
        self,
        store: FileStore,
        results: ResultSource,
        *,
        remote: RemoteFileSync | None = None,
    ) -> None:
        self._store = store
        self._results = results
        self._remote = remote

    async def execute(
        self,
        *,
        task: Task,
        target: DistributionTarget,
        secret: Any = None,
    ) -> str:
        edited = getattr(task, "result_override_bytes", None)
        blob = edited() if callable(edited) else None
        if blob is None:
            if not task.result_uri:
                raise ValidationError("task has no result to sync")
            blob = await self._results.get(task.result_uri)
        prefix = target.path_prefix or ""
        enforce_task_prefix(task, prefix)
        path = f"{prefix}/{task.id}.bin"
        if target.host:
            # A declared external host must actually receive the bytes; never
            # report ``delivered`` for a local in-memory write.
            if self._remote is None:
                raise UpstreamError("external file sync adapter is not configured")
            if secret is None:
                raise ValidationError("file sync credential is required")
            return await self._remote.put(
                host=target.host,
                key=_key(task.tenant_id, task.owner_uid, path),
                blob=blob,
                secret=secret,
            )
        return await self._store.put(
            tenant_id=task.tenant_id, owner_uid=task.owner_uid, path=path, blob=blob
        )