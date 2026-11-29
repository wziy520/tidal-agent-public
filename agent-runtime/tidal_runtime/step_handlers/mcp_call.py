"""mcp_call: one allowlisted MCP tool call through the gateway."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    bounded,
    failure,
    is_identifier,
    is_mcp_tool_path,
    resolved_inputs,
)


class MCPCallHandler:
    name = "mcp_call"

    def __init__(self, max_result_bytes: int = 256 * 1024) -> None:
        self._max_result_bytes = max_result_bytes

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            server = inputs.get("server")
            tool = inputs.get("tool")
            if not is_identifier(server) or not is_mcp_tool_path(tool):
                raise FatalError("mcp_call requires a valid server and tool")
            arguments = inputs.get("args") or inputs.get("arguments")
            if arguments is None:
                arguments = {
                    key: value
                    for key, value in inputs.items()
                    if key not in {"server", "tool", "args", "arguments"}
                }
            if not isinstance(arguments, Mapping):
                raise FatalError("mcp_call args must be an object")
            result = await ctx.mcp.call(str(server), str(tool), dict(arguments))
            value, truncated = bounded(result, self._max_result_bytes)
            outputs: dict[str, Any] = {"tool_result": value}
            for name in step.outputs:
                key = str(name)
                if key in outputs:
                    continue
                if isinstance(value, Mapping) and key in value:
                    outputs[key] = value[key]
                else:
                    outputs[key] = value
            return StepResult.ok(
                outputs,
                detail={
                    "untrusted": True,
                    "truncated": truncated,
                    "server": server,
                    "tool": tool,
                },
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - classify transient upstreams
            return failure(exc)