"""Sandbox → runner approval store.

The workflow runs in an isolated Job with no database credentials; the
``approval_gate`` step therefore reads/writes its record through the runner's
authenticated internal API (the same task token used for heartbeat/artifacts).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

import httpx

from tidal_runtime.errors import RetryableError
from tidal_runtime.step_handlers.approval_gate import ApprovalRecord
from tidal_runtime.step_handlers.approval_store import (
    record_from_dict,
    record_to_dict,
)


class HttpApprovalStore:
    """``ApprovalStore`` backed by ``/internal/v1/tasks/{id}/approvals``."""

    def __init__(
        self,
        endpoint: str,
        token_provider: Callable[[], str | None],
        *,
        timeout_s: float = 10.0,
        client_factory: Any | None = None,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._token_provider = token_provider
        self._timeout_s = timeout_s
        self._client_factory = client_factory or httpx.AsyncClient
        self._task_id = ""
        self._tenant_id = ""
        self._owner_uid = ""

    def bind_task(self, task_id: str, tenant_id: str, owner_uid: str) -> None:
        self._task_id = task_id
        self._tenant_id = tenant_id
        self._owner_uid = owner_uid

    async def get(self, approval_id: str) -> ApprovalRecord | None:
        data = await self._request("GET", approval_id)
        return None if data is None else record_from_dict(data)

    async def upsert(self, record: ApprovalRecord) -> ApprovalRecord:
        payload = record_to_dict(record)
        payload.update(
            {
                "task_id": record.task_id or self._task_id,
                "tenant_id": record.tenant_id or self._tenant_id,
                "owner_uid": record.owner_uid or self._owner_uid,
            }
        )
        data = await self._request(
            "PUT", record.approval_id, payload=payload
        )
        if not isinstance(data, Mapping):
            raise RetryableError("approval endpoint returned no record")
        return record_from_dict(data)

    async def _request(
        self, method: str, approval_id: str, *, payload: Mapping[str, Any] | None = None
    ) -> Mapping[str, Any] | None:
        token = self._token_provider()
        if not token:
            raise RetryableError("task token is unavailable")
        url = (
            f"{self._endpoint}/internal/v1/tasks/{self._task_id}"
            f"/approvals/{approval_id}"
        )
        headers = {"Authorization": f"Bearer {token}"}
        try:
            async with self._client_factory(timeout=self._timeout_s) as client:
                response = await client.request(
                    method, url, json=payload, headers=headers
                )
        except httpx.HTTPError as exc:
            raise RetryableError(f"approval endpoint unavailable: {exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 500:
            raise RetryableError(
                f"approval endpoint failed with {response.status_code}"
            )
        if response.status_code >= 400:
            raise RetryableError(
                f"approval request rejected with {response.status_code}"
            )
        body = response.json()
        data = body.get("data") if isinstance(body, Mapping) else None
        if not isinstance(data, Mapping):
            raise RetryableError("approval endpoint returned an invalid envelope")
        return data


__all__ = ["HttpApprovalStore"]