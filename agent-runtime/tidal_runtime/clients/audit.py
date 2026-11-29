"""Sandbox → runner audit sink.

The sandboxed Job has no database credentials.  Step- and command-level audit
evidence is therefore posted to the runner's authenticated internal API; the
runner appends it to the shared hash-chained audit log under the task token's
tenant.  Audit transport failures are logged and never fail the task: losing an
audit line must not turn a successful DAG into a failure.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

import httpx

LOGGER = logging.getLogger("tidal_runtime.audit")


class HttpAuditSink:
    """Best-effort ``append(entry)`` client for ``/internal/v1/tasks/{id}/audit``."""

    def __init__(
        self,
        endpoint: str,
        token_provider: Callable[[], str | None],
        *,
        task_id: str = "",
        timeout_s: float = 5.0,
        client_factory: Any | None = None,
    ) -> None:
        self._endpoint = endpoint.rstrip("/")
        self._token_provider = token_provider
        self._task_id = task_id
        self._timeout_s = timeout_s
        self._client_factory = client_factory or httpx.AsyncClient

    def bind_task(self, task_id: str) -> None:
        self._task_id = task_id

    async def append(self, entry: Mapping[str, Any]) -> None:
        dump = getattr(entry, "model_dump", None)
        event = dump(mode="json") if dump is not None else dict(entry)
        ts = event.get("ts")
        if ts is None:
            event["ts"] = datetime.now(UTC).isoformat()
        elif not isinstance(ts, str):
            event["ts"] = ts.isoformat()
        token = self._token_provider()
        if not token or not self._task_id:
            LOGGER.warning("audit_sink_unavailable", extra={"reason": "no token"})
            return
        url = f"{self._endpoint}/internal/v1/tasks/{self._task_id}/audit"
        try:
            async with self._client_factory(timeout=self._timeout_s) as client:
                response = await client.post(
                    url,
                    json=event,
                    headers={"Authorization": f"Bearer {token}"},
                )
        except Exception as exc:  # noqa: BLE001 - audit is best effort
            LOGGER.warning("audit_sink_transport_failed", extra={"error": str(exc)})
            return
        if response.status_code >= 400:
            LOGGER.warning(
                "audit_sink_rejected",
                extra={"status": response.status_code, "task_id": self._task_id},
            )


__all__ = ["HttpAuditSink"]