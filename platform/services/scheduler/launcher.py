"""HTTP ``JobLauncher`` client for the runner service (contract §6).

The scheduler never imports the K8s SDK; runner owns get-or-create semantics.
The three contract commands map to the runner job-control endpoints:

* ``POST /internal/v1/jobs``                  (launch)
* ``POST /internal/v1/jobs/{name}/cancel``    (cancel)
* ``POST /internal/v1/jobs/{name}/drain``     (signal_drain)

A launch 404 is a hard error (the runner route is missing or the upstream is
misconfigured) and must roll the admission back.  Cancel/drain treat a 404 as
an error too: only the runner can *confirm* a job is gone, by returning
``200 {"already_gone": true}``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

import httpx

from tidal.errors import UpstreamError
from tidal.models import Task, Tenant

logger = logging.getLogger(__name__)

DEFAULT_TIMEOUT_S = 10.0
LAUNCH_PATH = "/internal/v1/jobs"
SUCCESS_CODES = frozenset({200, 201, 202, 204, 409})


class RunnerJobLauncher:
    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        token: str | None = None,
        token_provider: Callable[[], str | None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url, timeout=timeout_s
        )
        self._token = token
        self._token_provider = token_provider

    def _headers(self) -> dict[str, str]:
        token = (
            self._token_provider() if self._token_provider is not None else self._token
        )
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def launch(self, task: Task, tenant: Tenant) -> str:
        payload = {
            "task": task.model_dump(mode="json"),
            "tenant": tenant.model_dump(mode="json"),
        }
        response = await self._request("POST", LAUNCH_PATH, json=payload)
        if response.status_code == 409:
            return f"tidal-{task.id[:8]}"
        try:
            body = response.json()
        except ValueError:
            body = {}
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, dict):
            data = body if isinstance(body, dict) else {}
        return str(data.get("job_name") or f"tidal-{task.id[:8]}")

    async def cancel(self, job_name: str) -> None:
        await self._request("POST", f"{LAUNCH_PATH}/{job_name}/cancel")

    async def signal_drain(self, job_name: str) -> None:
        await self._request("POST", f"{LAUNCH_PATH}/{job_name}/drain")

    async def _request(
        self,
        method: str,
        path: str,
        *,
        json: dict | None = None,
    ) -> httpx.Response:
        try:
            response = await self._client.request(
                method, path, json=json, headers=self._headers()
            )
        except httpx.HTTPError as exc:
            raise UpstreamError(f"runner request failed: {method} {path}") from exc
        if response.status_code not in SUCCESS_CODES:
            raise UpstreamError(
                f"runner returned {response.status_code} for {method} {path}"
            )
        return response

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()