"""HTTP adapters for the shared handlers' external services.

These adapters are constructed by the production composition root (runner /
agent-runtime host) so ``data_query`` and ``file_sync`` steps do not fail with
"adapter is not configured".  No credentials are embedded: every request uses
a short-lived task token from ``token_provider``.
"""

from __future__ import annotations

import base64
import os
from collections.abc import Mapping
from typing import Any

import httpx

from tidal_runtime.errors import FatalError, RetryableError

DATA_QUERY_URL_ENV = "TIDAL_DATA_QUERY_URL"
FILE_SYNC_URL_ENV = "TIDAL_FILE_SYNC_URL"
NOTIFY_URL_ENV = "TIDAL_NOTIFY_URL"
# Optional service credential for the notifier's internal API; when unset the
# adapter authenticates with the short-lived task token instead.
NOTIFY_TOKEN_ENV = "TIDAL_NOTIFY_SERVICE_TOKEN"


class HttpDataQueryAdapter:
    def __init__(
        self,
        base_url: str,
        token_provider: Any,
        *,
        client: Any = None,
        timeout_s: float = 30.0,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/internal/v1/data/query"
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def query(
        self, sql: str, *, timeout_s: float, max_rows: int
    ) -> list[Mapping[str, Any]]:
        token = self._token_provider()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = await self._client.post(
            self._url,
            headers=headers,
            json={"sql": sql, "timeout_s": timeout_s, "max_rows": max_rows},
        )
        payload = _response_payload(response)
        rows = payload.get("data", payload.get("rows", []))
        if not isinstance(rows, list):
            raise RetryableError("data platform returned a malformed row set")
        return [row for row in rows if isinstance(row, Mapping)]

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class HttpNotifyAdapter:
    """Posts ``notify`` events to the notifier's internal API."""

    def __init__(
        self,
        base_url: str,
        token_provider: Any,
        *,
        client: Any = None,
        timeout_s: float = 10.0,
        service_token: str | None = None,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/internal/v1/notify"
        self._token_provider = token_provider
        self._service_token = service_token or ""
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def notify(self, uid: str, event: str, payload: dict[str, Any]) -> None:
        token = self._service_token or self._token_provider()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = await self._client.post(
            self._url,
            headers=headers,
            json={"uid": uid, "event": event, "payload": dict(payload or {})},
        )
        _response_payload(response)

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


class HttpFileSyncAdapter:
    def __init__(
        self,
        base_url: str,
        token_provider: Any,
        *,
        client: Any = None,
        timeout_s: float = 60.0,
    ) -> None:
        self._url = f"{base_url.rstrip('/')}/internal/v1/files/sync"
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def put(
        self, *, tenant_id: str, owner_uid: str, path: str, blob: bytes
    ) -> str:
        token = self._token_provider()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        response = await self._client.post(
            self._url,
            headers=headers,
            json={
                "tenant_id": tenant_id,
                "owner_uid": owner_uid,
                "path": path,
                "blob_b64": base64.b64encode(blob).decode("ascii"),
            },
        )
        payload = _response_payload(response)
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if isinstance(data, Mapping) and data.get("uri"):
            return str(data["uri"])
        if isinstance(payload, Mapping) and payload.get("uri"):
            return str(payload["uri"])
        raise RetryableError("file sync adapter returned no uri")

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()


def _response_payload(response: Any) -> Mapping[str, Any]:
    status = int(getattr(response, "status_code", 0))
    if status >= 500:
        raise RetryableError(f"upstream service returned {status}")
    if status >= 300:
        raise FatalError(f"upstream service rejected the request ({status})")
    try:
        payload = response.json()
    except ValueError as exc:
        raise RetryableError("upstream service returned invalid JSON") from exc
    if not isinstance(payload, Mapping):
        raise RetryableError("upstream service returned a malformed envelope")
    return payload


def adapters_from_env(
    token_provider: Any, *, client: Any = None
) -> dict[str, Any]:
    """Build only the adapters whose service URLs are configured."""

    adapters: dict[str, Any] = {}
    data_url = os.environ.get(DATA_QUERY_URL_ENV, "")
    if data_url:
        adapters["data_query_adapter"] = HttpDataQueryAdapter(
            data_url, token_provider, client=client
        )
    files_url = os.environ.get(FILE_SYNC_URL_ENV, "")
    if files_url:
        adapters["file_sync_adapter"] = HttpFileSyncAdapter(
            files_url, token_provider, client=client
        )
    notify_url = os.environ.get(NOTIFY_URL_ENV, "")
    if notify_url:
        adapters["notifier"] = HttpNotifyAdapter(
            notify_url,
            token_provider,
            client=client,
            service_token=os.environ.get(NOTIFY_TOKEN_ENV),
        )
    return adapters