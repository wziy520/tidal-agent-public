"""Helpers shared by the 12 common step handlers (spec 13 section 4)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from typing import Any

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError, RetryableError

LOGGER = logging.getLogger("tidal_runtime.audit")
RETRYABLE_CODES = frozenset({"retryable", "timeout", "upstream_error"})
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MCP_PATH_SEGMENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
TEMPLATE = re.compile(r"\$\{([^{}]+)\}")
_MISSING = object()


def _mapping_sources(ctx: Any):
    yield getattr(ctx, "resolved_context", None)
    yield getattr(ctx, "params", None)
    yield getattr(getattr(ctx, "task", None), "params", None)


def _walk(value: Any, parts: list[str]) -> Any:
    current = value
    for part in parts:
        if not isinstance(current, Mapping) or part not in current:
            return _MISSING
        current = current[part]
    return current


def lookup_context(ctx: Any, key: str, default: Any = None) -> Any:
    """Look up ``key`` (supports dotted ``step.output`` paths).

    Search order: resolved context, params, task params, then completed step
    outputs (both ``s1.output`` and a global output name).
    """

    if not isinstance(key, str) or not key:
        return default
    key = key.strip()
    if key.startswith("params."):
        key = key[len("params.") :]
    parts = key.split(".")
    for source in _mapping_sources(ctx):
        if not isinstance(source, Mapping):
            continue
        if key in source:
            return source[key]
        value = _walk(source, parts)
        if value is not _MISSING:
            return value
    outputs = getattr(ctx, "step_outputs", None)
    if isinstance(outputs, Mapping):
        if len(parts) > 1 and parts[0] in outputs:
            value = _walk(outputs[parts[0]], parts[1:])
            if value is not _MISSING:
                return value
        if key in outputs:
            return outputs[key]
        for step_id in sorted(outputs, key=str):
            value = outputs[step_id]
            if isinstance(value, Mapping) and key in value:
                return value[key]
    return default


def context_value(ctx: Any, key: str, default: Any = None) -> Any:
    """Look a value up in resolved context, params, then task attributes."""

    value = lookup_context(ctx, key, _MISSING)
    if value is not _MISSING:
        return value
    task = getattr(ctx, "task", None)
    if task is not None and hasattr(task, key):
        return getattr(task, key)
    return default


def task_id(ctx: Any) -> str:
    return str(getattr(getattr(ctx, "task", None), "id", ""))


def tenant_id(ctx: Any) -> str:
    return str(getattr(getattr(ctx, "task", None), "tenant_id", ""))


async def audit_event(
    ctx: Any, action: str, *, target: str = "", **payload: Any
) -> None:
    """Best-effort sandbox audit; an audit outage never fails the step."""

    sink = getattr(ctx, "audit", None)
    if sink is None:
        return
    try:
        await sink.append(
            {
                "action": action,
                "target": target or task_id(ctx),
                "payload": payload,
            }
        )
    except Exception:  # noqa: BLE001 - audit must not mask task results
        LOGGER.warning("sandbox_audit_append_failed", extra={"action": action})


def owner_uid(ctx: Any) -> str:
    return str(context_value(ctx, "owner_uid", "") or "")


def resolve_templates(value: Any, ctx: Any) -> Any:
    """Resolve ``${params.x}`` / ``${x}`` / ``${step.output}`` placeholders.

    A string that is exactly one placeholder keeps the value's type (lists and
    mappings pass through).  Inline placeholders are rendered as text; an
    unresolvable placeholder is left verbatim so callers can fail fast where
    the reference is required.
    """

    if isinstance(value, str):
        match = TEMPLATE.fullmatch(value)
        if match is not None:
            found = lookup_context(ctx, match.group(1), _MISSING)
            return value if found is _MISSING else found

        def _replace(match: re.Match[str]) -> str:
            found = lookup_context(ctx, match.group(1), _MISSING)
            if found is _MISSING or found is None:
                return match.group(0)
            if isinstance(found, (list, tuple)):
                return ",".join(_render_scalar(item) for item in found)
            if isinstance(found, Mapping):
                for key in ("id", "name", "uri", "url", "ref"):
                    if found.get(key) not in (None, ""):
                        return _render_scalar(found[key])
                return json.dumps(dict(found), sort_keys=True, default=str)
            return _render_scalar(found)

        return TEMPLATE.sub(_replace, value)
    if isinstance(value, Mapping):
        return {key: resolve_templates(item, ctx) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [resolve_templates(item, ctx) for item in value]
    return value


def unresolved_template(value: Any) -> str | None:
    """Return the first unresolved ``${...}`` placeholder, if any."""

    if isinstance(value, str):
        match = TEMPLATE.search(value)
        return match.group(0) if match is not None else None
    if isinstance(value, Mapping):
        for item in value.values():
            found = unresolved_template(item)
            if found is not None:
                return found
    if isinstance(value, (list, tuple)):
        for item in value:
            found = unresolved_template(item)
            if found is not None:
                return found
    return None


def _render_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def declared_outputs(step: StepDef) -> list[str]:
    return [str(name) for name in step.outputs]


def resolved_inputs(step: StepDef, ctx: Any) -> dict[str, Any]:
    return resolve_templates(step.inputs, ctx)


def input_value(step: StepDef, ctx: Any, key: str, default: Any = None) -> Any:
    return resolved_inputs(step, ctx).get(key, default)


def canonical_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
        ensure_ascii=False,
    ).encode("utf-8")


def as_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    return canonical_bytes(value)


def is_identifier(value: Any) -> bool:
    return isinstance(value, str) and bool(IDENTIFIER.match(value)) and ".." not in value


def is_mcp_tool_path(value: Any) -> bool:
    """Validate ``server/resource/path`` tools from ``mcp://server/path`` refs.

    Each segment must be an identifier-like token; traversal, absolute paths,
    empty segments and duplicated slashes are rejected.
    """

    if not isinstance(value, str) or not value or value.startswith("/"):
        return False
    if "\\" in value or ".." in value.split("/"):
        return False
    segments = value.split("/")
    return bool(segments) and all(MCP_PATH_SEGMENT.match(seg) for seg in segments)


def bounded(value: Any, max_bytes: int) -> tuple[Any, bool]:
    raw = canonical_bytes(value)
    if len(raw) <= max_bytes:
        return value, False
    return {"truncated": True, "max_result_bytes": max_bytes, "bytes": len(raw)}, True


def classify_error(exc: Exception) -> StepResult:
    retryable = (
        isinstance(exc, RetryableError)
        or bool(getattr(exc, "retryable", False))
        or isinstance(exc, TimeoutError)
        or exc.__class__.__name__ in {"RetryableError", "TimeoutError"}
        or getattr(exc, "code", "") in RETRYABLE_CODES
    )
    message = str(exc) or exc.__class__.__name__
    return StepResult.retryable(message) if retryable else StepResult.fatal(message)


def failure(exc: Exception) -> StepResult:
    """Map a handler failure to the retryable/fatal contract."""

    if isinstance(exc, RetryableError):
        return StepResult.retryable(str(exc) or exc.code)
    if isinstance(exc, FatalError):
        return StepResult.fatal(str(exc) or exc.code)
    return classify_error(exc)


def require(value: Any, name: str) -> Any:
    if value is None or value == "":
        raise FatalError(f"missing required input: {name}")
    return value


def masked_row(row: Mapping[str, Any], columns: list[str] | tuple[str, ...]) -> dict[str, Any]:
    masked = dict(row)
    for column in columns:
        if column in masked:
            masked[column] = "***"
    return masked