"""HTTP client for the deployed distributor service.

The API server never performs git/file delivery itself: production wiring
points ``TIDAL_DISTRIBUTOR_URL`` at the distributor Deployment and adoption
calls ``POST /internal/v1/distribute/{task_id}`` with the shared service token.
"""

from __future__ import annotations

from typing import Any

import httpx

from tidal.distribution import DistributionRecord
from tidal.errors import UpstreamError, ValidationError


class RemoteDistributor:
    """Minimal ``Distributor`` protocol implementation over HTTP."""

    def __init__(
        self,
        base_url: str,
        service_token: str,
        *,
        timeout_s: float = 60.0,
        client_factory: Any | None = None,
    ) -> None:
        base = (base_url or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise ValidationError("distributor_url must be an http(s) URL")
        if not service_token:
            raise ValidationError(
                "distributor_service_token is required when distributor_url is set"
            )
        self._base_url = base
        self._token = service_token
        self._timeout_s = timeout_s
        self._client_factory = client_factory or httpx.AsyncClient

    async def distribute(self, task_id: str) -> list[DistributionRecord]:
        data = await self._call(
            "POST", f"/internal/v1/distribute/{task_id}"
        )
        rows = data.get("records") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            raise UpstreamError("distributor returned an invalid response")
        return [DistributionRecord.model_validate(row) for row in rows]

    async def execute(self, record_id: str) -> DistributionRecord:
        data = await self._call(
            "POST", f"/internal/v1/distributions/{record_id}/retry"
        )
        if not isinstance(data, dict):
            raise UpstreamError("distributor returned an invalid response")
        return DistributionRecord.model_validate(data)

    async def _call(self, method: str, path: str) -> Any:
        headers = {"Authorization": f"Bearer {self._token}"}
        try:
            async with self._client_factory(timeout=self._timeout_s) as client:
                response = await client.request(
                    method, f"{self._base_url}{path}", headers=headers
                )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"distributor unavailable: {exc}") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise UpstreamError("distributor returned non-JSON") from exc
        if response.status_code >= 400 or not body.get("success", False):
            error = body.get("error") or {}
            message = error.get("message") or "distributor request failed"
            raise UpstreamError(str(message))
        return body.get("data")


__all__ = ["RemoteDistributor"]