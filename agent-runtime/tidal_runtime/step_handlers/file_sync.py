"""file_sync: deliver artifacts into the user's tenant storage.

The path prefix must stay inside the task owner's namespace; cross-owner and
cross-tenant prefixes fail closed.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, Protocol

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    as_bytes,
    failure,
    owner_uid,
    resolved_inputs,
    tenant_id,
)

SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class FileSyncAdapter(Protocol):
    async def put(
        self, *, tenant_id: str, owner_uid: str, path: str, blob: bytes
    ) -> str: ...


class FileSyncHandler:
    name = "file_sync"

    def __init__(self, adapter: FileSyncAdapter | None = None) -> None:
        self._adapter = adapter

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            prefix = str(inputs.get("path_prefix") or "")
            owner = owner_uid(ctx)
            tenant = tenant_id(ctx)
            if not owner:
                raise FatalError("file_sync requires an owner uid")
            segments = self._segments(prefix)
            self._enforce_owner(segments, owner)
            artifacts = inputs.get("artifacts") or inputs.get("files") or {}
            if not isinstance(artifacts, Mapping):
                raise FatalError("file_sync artifacts must be a name->bytes object")
            adapter = self._adapter
            if adapter is None:
                raise FatalError("file_sync adapter is not configured")
            uris: list[str] = []
            for name, content in artifacts.items():
                safe_name = self._file_name(str(name))
                path = "/".join([*segments, safe_name]) if segments else safe_name
                uri = await adapter.put(
                    tenant_id=tenant,
                    owner_uid=owner,
                    path=path,
                    blob=as_bytes(content),
                )
                uris.append(uri)
            return StepResult.ok({"file_uris": uris}, detail={"owner_uid": owner})
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - storage outages retry
            return StepResult.retryable(str(exc) or "file_sync failed")

    @staticmethod
    def _segments(prefix: str) -> list[str]:
        if prefix.startswith("/") or ".." in prefix.split("/"):
            raise FatalError("file_sync prefix must be a relative path")
        segments = [segment for segment in prefix.split("/") if segment]
        for segment in segments:
            if not SEGMENT.match(segment):
                raise FatalError(f"invalid file_sync path segment: {segment}")
            if segment == "tenants":
                raise FatalError("file_sync prefix must not target the tenant root")
        return segments

    @staticmethod
    def _enforce_owner(segments: list[str], owner: str) -> None:
        if "users" in segments:
            index = segments.index("users")
            if index + 1 >= len(segments) or segments[index + 1] != owner:
                raise FatalError("file_sync prefix escapes the task owner")
        if (
            segments
            and segments[0] == "u"
            and (len(segments) < 2 or segments[1] != owner)
        ):
            raise FatalError("file_sync prefix must be under u/<owner_uid>/")
        if owner not in segments:
            raise FatalError("file_sync prefix must include the owner uid")

    @staticmethod
    def _file_name(name: str) -> str:
        if "/" in name or "\\" in name or name in {"", ".", ".."}:
            raise FatalError("file_sync artifact name must be a flat file name")
        if not SEGMENT.match(name):
            raise FatalError(f"invalid file_sync artifact name: {name}")
        return name