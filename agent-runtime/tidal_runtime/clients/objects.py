"""Object storage access (presigned S3-compatible endpoints, no credentials)."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Protocol

import httpx

from tidal_runtime.errors import FatalError, ObjectNotFound, RetryableError, RuntimeFailure

_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class ObjectStore(Protocol):
    async def put(self, key: str, data: bytes) -> str: ...

    async def get(self, key: str) -> bytes: ...

    async def list_keys(self, prefix: str) -> list[str]: ...

    async def get_uri(self, uri: str) -> bytes: ...


def validate_key(key: str) -> str:
    if not key or key.startswith("/") or "\\" in key:
        raise FatalError("invalid_object_key")
    segments = key.split("/")
    if ".." in segments or "." in segments or not all(_SEGMENT.match(s) for s in segments):
        raise FatalError("invalid_object_key")
    return key


class InMemoryObjectStore:
    """Development/test store rooted at one task prefix."""

    def __init__(self, root_uri: str = "s3://tidal-artifacts/10086/task/") -> None:
        self.root_uri = root_uri.rstrip("/") + "/"
        self.objects: dict[str, bytes] = {}
        self.writes: list[str] = []

    async def put(self, key: str, data: bytes) -> str:
        validate_key(key)
        self.objects[key] = data
        self.writes.append(key)
        return self.root_uri + key

    async def get(self, key: str) -> bytes:
        validate_key(key)
        try:
            return self.objects[key]
        except KeyError as exc:
            raise ObjectNotFound(key) from exc

    async def list_keys(self, prefix: str) -> list[str]:
        return sorted(key for key in self.objects if key.startswith(prefix))

    async def get_uri(self, uri: str) -> bytes:
        if uri.startswith(self.root_uri):
            return await self.get(uri[len(self.root_uri) :])
        if uri.startswith("s3://"):
            raise FatalError("object_uri_escapes_task_prefix")
        return await self.get(uri)


class PresignObjectStore:
    """Uploads/downloads via runner-issued, prefix-bound presigned URLs."""

    def __init__(
        self,
        endpoint: str,
        *,
        task_id: str,
        tenant_id: str,
        bucket: str,
        token_provider: Callable[[], str | None],
        root_uri: str,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 60.0,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._task_id = task_id
        self._tenant_id = tenant_id
        self._bucket = bucket
        self._token_provider = token_provider
        self._root_uri = root_uri.rstrip("/") + "/"
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    def _headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def _presign(self, key: str, method: str, size: int = 0) -> str:
        validate_key(key)
        try:
            response = await self._client.post(
                f"{self._endpoint}/internal/v1/artifacts/presign",
                json={
                    "task_id": self._task_id,
                    "tenant_id": self._tenant_id,
                    "key": key,
                    "method": method,
                    "size": size,
                },
                headers=self._headers(),
            )
        except httpx.HTTPError as exc:
            raise RetryableError(f"presign_transport: {exc}") from exc
        if response.status_code == 429 or response.status_code >= 500:
            raise RetryableError(f"presign_status_{response.status_code}")
        if response.status_code >= 300:
            raise FatalError(f"presign_status_{response.status_code}")
        return str(response.json()["url"])

    async def put(self, key: str, data: bytes) -> str:
        url = await self._presign(key, "PUT", len(data))
        try:
            response = await self._client.put(url, content=data)
        except httpx.HTTPError as exc:
            raise RetryableError(f"object_put_transport: {exc}") from exc
        if response.status_code >= 500:
            raise RetryableError(f"object_put_status_{response.status_code}")
        if response.status_code >= 300:
            raise FatalError(f"object_put_status_{response.status_code}")
        return self._root_uri + key

    async def get(self, key: str) -> bytes:
        url = await self._presign(key, "GET")
        try:
            response = await self._client.get(url)
        except httpx.HTTPError as exc:
            raise RetryableError(f"object_get_transport: {exc}") from exc
        if response.status_code == 404:
            raise ObjectNotFound(key)
        if response.status_code >= 500:
            raise RetryableError(f"object_get_status_{response.status_code}")
        if response.status_code >= 300:
            raise FatalError(f"object_get_status_{response.status_code}")
        return response.content

    async def list_keys(self, prefix: str) -> list[str]:
        raise RuntimeFailure("object_listing_unsupported")

    async def get_uri(self, uri: str) -> bytes:
        if uri.startswith(self._root_uri):
            return await self.get(uri[len(self._root_uri) :])
        expected = f"s3://{self._bucket}/{self._tenant_id}/{self._task_id}/"
        if uri.startswith("s3://") and not uri.startswith(expected):
            raise FatalError("object_uri_escapes_task_prefix")
        return await self.get(uri.split("/", 3)[-1])

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()