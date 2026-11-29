"""fetch_context: JIT resolution of user context refs via mcp-gateway.

Only references and metadata leave the gateway; credentials never enter the
sandbox.  A connector outage degrades to a pre-resolved snapshot when one is
available, otherwise the step is retryable.  Optional refs never fail a step;
non-optional refs fail fast.

Declared step outputs are logical names for the fetched references: named
values are matched against structured MCP results first, then assigned to the
references in declaration order (the 13a/13b convention, e.g. US-302's
``[requirements, commits, tests]``).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, urlsplit

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError, RetryableError
from tidal_runtime.step_handlers.base import (
    bounded,
    context_value,
    failure,
    is_identifier,
    is_mcp_tool_path,
    lookup_context,
    resolve_templates,
    resolved_inputs,
    unresolved_template,
)

_MISSING = object()
CANONICAL_OUTPUTS = ("ctx_bundle", "ref_manifest")


def parse_mcp_ref(uri: str) -> tuple[str, str, dict[str, Any]]:
    """Parse ``mcp://server/path/tool?arg=v`` and ``mcp:server#tool``."""

    if uri.startswith("mcp://"):
        parsed = urlsplit(uri)
        server = parsed.netloc
        raw_path = parsed.path
        tool = raw_path[1:] if raw_path.startswith("/") else raw_path
        arguments = {
            key: values[-1] if len(values) == 1 else values
            for key, values in parse_qs(parsed.query, keep_blank_values=True).items()
        }
        return server, tool, arguments
    remainder = uri.split(":", 1)[1] if ":" in uri else uri
    server, _, tool = remainder.partition("#")
    return server, tool or "fetch", {}


def validate_mcp_ref(server: str, tool: str) -> None:
    if not is_identifier(server):
        raise FatalError(f"invalid mcp server: {server!r}")
    if not is_mcp_tool_path(tool):
        raise FatalError(f"invalid mcp tool path: {tool!r}")


class FetchContextHandler:
    name = "fetch_context"

    def __init__(self, max_result_bytes: int = 256 * 1024) -> None:
        self._max_result_bytes = max_result_bytes

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            refs = inputs.get("refs")
            if refs is None:
                refs = context_value(ctx, "context_refs", []) or []
            if isinstance(refs, (str, Mapping)):
                refs = [refs]
            if not isinstance(refs, (list, tuple)):
                raise FatalError("fetch_context refs must be a list")
            bundle: dict[str, Any] = {}
            manifest: list[dict[str, Any]] = []
            resolved_refs: list[tuple[str, Any, bool]] = []
            for raw in refs:
                uri, optional, max_bytes = self._ref(raw, self._max_result_bytes)
                resolved_uri = resolve_templates(uri, ctx)
                if not isinstance(resolved_uri, str):
                    resolved_uri = str(resolved_uri)
                placeholder = unresolved_template(resolved_uri)
                if placeholder and not optional:
                    raise FatalError(
                        f"unresolved context placeholder {placeholder} in {resolved_uri}"
                    )
                kind = resolved_uri.split(":", 1)[0].lower()
                if kind == "mcp":
                    value = await self._mcp_ref(
                        ctx, resolved_uri, optional, max_bytes, bundle, manifest
                    )
                else:
                    value = self._local_ref(ctx, resolved_uri, kind, bundle, manifest)
                if value is not _MISSING:
                    resolved_refs.append((resolved_uri, value, bool(placeholder)))
            outputs = self._named_outputs(step, ctx, resolved_refs)
            outputs["ctx_bundle"] = bundle
            outputs["ref_manifest"] = manifest
            return StepResult.ok(
                outputs,
                detail={
                    "resolved": sum(
                        1 for item in manifest if item["status"] == "resolved"
                    ),
                    "refs": len(manifest),
                },
            )
        except Exception as exc:  # noqa: BLE001 - map to step contract
            return failure(exc)

    async def _mcp_ref(
        self,
        ctx: Any,
        uri: str,
        optional: bool,
        max_bytes: int,
        bundle: dict[str, Any],
        manifest: list[dict[str, Any]],
    ) -> Any:
        server, tool, arguments = parse_mcp_ref(uri)
        validate_mcp_ref(server, tool)
        try:
            result = await ctx.mcp.call(server, tool, arguments)
        except FatalError:
            if not optional:
                raise
            snapshot = self._snapshot(ctx, uri, server)
            if snapshot is not None:
                bundle[uri] = snapshot
                manifest.append(
                    {"uri": uri, "kind": "mcp", "status": "degraded", "error": "fatal"}
                )
                return snapshot
            bundle[uri] = {"error": "connector rejected the reference"}
            manifest.append(
                {
                    "uri": uri,
                    "kind": "mcp",
                    "status": "degraded",
                    "optional": True,
                }
            )
            return _MISSING
        except Exception as exc:  # noqa: BLE001 - degrade or retry
            snapshot = self._snapshot(ctx, uri, server)
            if snapshot is not None:
                bundle[uri] = snapshot
                manifest.append(
                    {
                        "uri": uri,
                        "kind": "mcp",
                        "status": "degraded",
                        "error": str(exc),
                    }
                )
                return snapshot
            if optional:
                bundle[uri] = {"error": str(exc) or "connector unavailable"}
                manifest.append(
                    {
                        "uri": uri,
                        "kind": "mcp",
                        "status": "degraded",
                        "optional": True,
                        "error": str(exc),
                    }
                )
                return _MISSING
            raise RetryableError(str(exc) or "context connector unavailable") from exc
        value, truncated = bounded(result, max_bytes)
        bundle[uri] = value
        manifest.append(
            {
                "uri": uri,
                "kind": "mcp",
                "status": "resolved",
                "truncated": truncated,
            }
        )
        return value

    @staticmethod
    def _local_ref(
        ctx: Any,
        uri: str,
        kind: str,
        bundle: dict[str, Any],
        manifest: list[dict[str, Any]],
    ) -> Any:
        snapshot = FetchContextHandler._snapshot(ctx, uri, kind)
        if snapshot is not None:
            bundle[uri] = snapshot
            status = "resolved"
            value = snapshot
        else:
            value = {"ref": uri}
            bundle[uri] = value
            status = "referenced"
        manifest.append({"uri": uri, "kind": kind, "status": status})
        return value

    @staticmethod
    def _named_outputs(
        step: StepDef,
        ctx: Any,
        refs: list[tuple[str, Any, bool]],
    ) -> dict[str, Any]:
        """Map declared output names onto fetched references (13a/13b order)."""

        declared = [
            str(name) for name in step.outputs if str(name) not in CANONICAL_OUTPUTS
        ]
        if not declared:
            return {}
        merged: dict[str, Any] = {}
        for _uri, value, _placeholder in refs:
            if isinstance(value, Mapping):
                merged.update(value)
        outputs: dict[str, Any] = {}
        for name in declared:
            if name in merged:
                outputs[name] = merged[name]
        cursor = 0
        for name in declared:
            if name in outputs:
                continue
            found = lookup_context(ctx, name, _MISSING)
            if found is not _MISSING:
                outputs[name] = found
                continue
            if cursor < len(refs):
                uri, value, placeholder = refs[cursor]
                cursor += 1
                outputs[name] = (
                    {"ref": uri, "unresolved_placeholder": True}
                    if placeholder
                    else value
                )
                continue
            last_uri = refs[-1][0] if refs else ""
            outputs[name] = {"ref": last_uri, "name": name, "unresolved": True}
        return outputs

    @staticmethod
    def _ref(raw: Any, default_max_bytes: int) -> tuple[str, bool, int]:
        if isinstance(raw, Mapping):
            uri = str(raw.get("uri", ""))
            optional = bool(raw.get("optional", True))
            try:
                max_bytes = int(raw.get("max_result_bytes", default_max_bytes))
            except (TypeError, ValueError) as exc:
                raise FatalError("max_result_bytes must be an integer") from exc
            if not uri:
                raise FatalError("context ref is missing a uri")
            return uri, optional, max_bytes
        uri = str(raw)
        if not uri:
            raise FatalError("context ref is missing a uri")
        return uri, True, default_max_bytes

    @staticmethod
    def _snapshot(ctx: Any, uri: str, key: str) -> Any:
        resolved = getattr(ctx, "resolved_context", None)
        if isinstance(resolved, Mapping):
            if uri in resolved:
                return resolved[uri]
            snapshot = resolved.get(f"snapshot:{key}")
            if snapshot is not None:
                return snapshot
        return context_value(ctx, f"snapshot:{key}", None)