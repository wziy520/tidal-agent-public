"""notify: owner-only summary + deeplink notification."""

from __future__ import annotations

import logging
import os
from typing import Any, Protocol

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    context_value,
    failure,
    owner_uid,
    resolved_inputs,
    task_id,
)

LOGGER = logging.getLogger("tidal_runtime.step_handlers.notify")
DEFAULT_UID_ENV = "TIDAL_NOTIFY_DEFAULT_UID"


class NotifyAdapter(Protocol):
    async def notify(
        self, uid: str, event: str, payload: dict[str, Any]
    ) -> None: ...


class NotifyHandler:
    name = "notify"

    def __init__(
        self,
        adapter: NotifyAdapter | None = None,
        *,
        default_uid: str | None = None,
    ) -> None:
        self._adapter = adapter
        self._default_uid = default_uid or os.environ.get(DEFAULT_UID_ENV) or ""

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            event = str(
                inputs.get("event")
                or context_value(ctx, "event", "task.succeeded")
            )
            owner = owner_uid(ctx)
            requested = str(inputs.get("uid") or "")
            if requested and owner and requested != owner:
                raise FatalError("notify may only target the task owner")
            uid = requested or owner or self._default_uid
            payload: dict[str, Any] = {}
            if inputs.get("summary") is not None:
                payload["summary"] = str(inputs["summary"])
            if inputs.get("deeplink") is not None:
                payload["deeplink"] = str(inputs["deeplink"])
            if not payload:
                payload["task_id"] = task_id(ctx)
            if not uid:
                LOGGER.warning(
                    "notify_without_owner", extra={"task_id": task_id(ctx)}
                )
                return StepResult.ok(
                    {
                        "delivered": False,
                        "degraded": "missing_owner",
                        "event": event,
                        "uid": "",
                    },
                    detail={"reason": "owner_uid_not_injected"},
                )
            adapter = self._adapter or getattr(ctx, "notifier", None)
            if adapter is None:
                # Notification is an outbound side effect, not a workflow
                # result: report the degradation explicitly instead of failing
                # an otherwise successful DAG (audit + heartbeat carry it).
                LOGGER.warning(
                    "notify_adapter_missing", extra={"task_id": task_id(ctx)}
                )
                return StepResult.ok(
                    {
                        "delivered": False,
                        "degraded": "adapter_unavailable",
                        "event": event,
                        "uid": uid,
                    },
                    detail={"reason": "notify_adapter_not_configured"},
                )
            await adapter.notify(uid, event, payload)
            return StepResult.ok(
                {"delivered": True, "event": event, "uid": uid},
                detail={"dedupe_key": f"{uid}|{event}|{task_id(ctx)}"},
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - delivery retries
            return StepResult.retryable(str(exc) or "notify failed")