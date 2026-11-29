"""git_push: server-side push via the distributor (no force-push, MR fallback)."""

from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping
from typing import Any, Protocol

from pydantic import ValidationError as PydanticValidationError
from tidal.distribution import DistributionTarget
from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    as_bytes,
    resolved_inputs,
)


class GitPushAdapter(Protocol):
    async def push(
        self, *, task: Any, target: DistributionTarget, patch: bytes
    ) -> Mapping[str, Any]: ...


class HttpDistributorAdapter:
    """Calls the distributor's internal distribution endpoint."""

    def __init__(
        self,
        base_url: str,
        token_provider: Any,
        *,
        client: Any = None,
        timeout_s: float = 60.0,
    ) -> None:
        import httpx

        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=timeout_s)

    async def push(
        self, *, task: Any, target: DistributionTarget, patch: bytes
    ) -> Mapping[str, Any]:
        token = self._token_provider()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        body = {
            "target": target.model_dump(mode="json"),
            "patch_b64": base64.b64encode(patch).decode("ascii"),
            "patch_sha256": hashlib.sha256(patch).hexdigest(),
        }
        response = await self._client.post(
            f"{self._base_url}/internal/v1/distribute/{task.id}",
            headers=headers,
            json=body,
        )
        if response.status_code >= 300:
            raise RuntimeError(f"distributor returned {response.status_code}")
        payload = response.json()
        records = payload.get("data") or []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            returned = record.get("target")
            if not isinstance(returned, Mapping):
                continue
            if returned.get("kind") != target.kind:
                continue
            if any(
                returned.get(field) not in (None, getattr(target, field))
                for field in ("host", "repo", "branch")
            ):
                continue
            return record
        return {"state": "delivered"}


class GitPushHandler:
    name = "git_push"

    def __init__(self, adapter: GitPushAdapter | None = None) -> None:
        self._adapter = adapter

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            target = self._target(inputs)
            patch = as_bytes(inputs.get("patch") or inputs.get("patch_bytes") or b"")
            adapter = self._adapter
            if adapter is None:
                raise FatalError("git_push adapter is not configured")
            outcome = await adapter.push(
                task=getattr(ctx, "task", None), target=target, patch=patch
            )
            return self._outcome(outcome)
        except (FatalError, PydanticValidationError) as exc:
            return StepResult.fatal(str(exc))
        except Exception as exc:  # noqa: BLE001 - distributor transport retries
            return StepResult.retryable(str(exc) or "git push failed")

    @staticmethod
    def _target(inputs: Mapping[str, Any]) -> DistributionTarget:
        raw = inputs.get("target")
        if raw is None:
            raw = context_value_from_targets(inputs)
        if raw is None:
            raise FatalError("missing required input: target")
        if isinstance(raw, DistributionTarget):
            if raw.kind != "git_push":
                raise FatalError("git_push target must be kind=git_push")
            return raw
        if not isinstance(raw, Mapping):
            raise FatalError("git_push target must be an object")
        target = DistributionTarget.model_validate(dict(raw))
        if target.kind != "git_push":
            raise FatalError("git_push target must be kind=git_push")
        return target

    @staticmethod
    def _outcome(outcome: Mapping[str, Any]) -> StepResult:
        state = str(outcome.get("state", "delivered"))
        if state == "failed":
            return StepResult.retryable(str(outcome.get("error", "git push failed")))
        result_ref = outcome.get("result_ref")
        mr_url = outcome.get("mr_url")
        if state == "conflict_mr" or mr_url:
            return StepResult.ok(
                {"mr_url": mr_url, "commit_sha": result_ref, "state": state},
                detail={"conflict": True},
            )
        if state not in {"delivered", "pushed", "created"}:
            return StepResult.retryable(f"unexpected git push state: {state}")
        return StepResult.ok(
            {"commit_sha": result_ref or outcome.get("commit_sha"), "state": state}
        )


def context_value_from_targets(inputs: Mapping[str, Any]) -> Any:
    targets = inputs.get("distribution")
    if isinstance(targets, (list, tuple)):
        for item in targets:
            if isinstance(item, Mapping) and item.get("kind") == "git_push":
                return item
    return None