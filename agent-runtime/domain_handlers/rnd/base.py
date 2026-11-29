"""StepHandler protocol-compatible base for 大型科技制造企业 domain handlers."""

from __future__ import annotations

import inspect
import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

from .schema import StepDef

SECRET_INPUT_KEY = re.compile(
    r"(?i)(^|_)(password|secret|api_?key|access_key|private_key|credential)($|_)"
    r"|^token$|_token$|^token_"
)
# Approval tokens are proof objects, not credentials, and are safe to pass.
ALLOWED_TOKEN_INPUTS = frozenset({"approval_token", "dual_approval_token", "download_approval"})


class StepResult(BaseModel):
    """Result envelope returned to the workflow engine."""

    model_config = ConfigDict(frozen=True)

    status: Literal["succeeded", "failed", "skipped"] = "succeeded"
    outputs: dict[str, Any] = Field(default_factory=dict)
    metrics: dict[str, Any] = Field(default_factory=dict)
    artifacts: tuple[str, ...] = ()
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "succeeded"


_STEP_REF = re.compile(r"^\$\{([^{}]+)\}$")
_MISSING = object()


def _resolve_step_refs(value: Any, ctx: WorkflowContext) -> Any:
    """Resolve ``${output}`` references the shared engine leaves untouched.

    The engine only substitutes bare ``sN.name`` spellings; definitions also
    use ``${name}`` shorthand for outputs of earlier steps.
    """

    if isinstance(value, str):
        match = _STEP_REF.match(value)
        if match is None:
            return value
        found = _lookup_output(ctx, match.group(1).strip())
        return value if found is _MISSING else found
    if isinstance(value, Mapping):
        return {key: _resolve_step_refs(item, ctx) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_resolve_step_refs(item, ctx) for item in value]
    return value


def _lookup_output(ctx: WorkflowContext, key: str) -> Any:
    outputs = getattr(ctx, "step_outputs", None)
    if not isinstance(outputs, Mapping):
        return _MISSING
    if key in outputs:
        return outputs[key]
    if "." in key:
        step_id, _, path = key.partition(".")
        current: Any = outputs.get(step_id, _MISSING)
        for part in path.split("."):
            if not isinstance(current, Mapping) or part not in current:
                return _MISSING
            current = current[part]
        return current
    for step_id in sorted(outputs, key=str):
        value = outputs[step_id]
        if isinstance(value, Mapping) and key in value:
            return value[key]
    return _MISSING


class WorkflowContext(Protocol):
    params: dict[str, Any]
    llm: Any
    mcp: Any
    artifacts: Any
    log: logging.Logger

    def should_drain(self) -> bool: ...

    def resolve_inputs(self, step: StepDef) -> dict[str, Any]: ...


class StepHandler(Protocol):
    name: str

    async def execute(self, step: StepDef, ctx: WorkflowContext) -> StepResult: ...


@dataclass
class LocalContext:
    """Minimal WorkflowContext implementation for unit and fake e2e tests."""

    inputs: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    step_outputs: dict[str, Any] = field(default_factory=dict)
    llm: Any = None
    mcp: Any = None
    artifacts: Any = None
    checkpoints: list[tuple[int, dict[str, Any]]] = field(default_factory=list)
    emitted_artifacts: list[tuple[str, Any]] = field(default_factory=list)
    log: logging.Logger = field(default_factory=lambda: logging.getLogger("tidal_runtime.rnd"))
    workspace: str = "/workspace"

    def resolve_inputs(self, step: StepDef) -> dict[str, Any]:
        resolved: dict[str, Any] = {}
        for name in step.inputs:
            if name in self.inputs:
                resolved[name] = self.inputs[name]
            elif name in self.step_outputs:
                resolved[name] = self.step_outputs[name]
            else:
                resolved[name] = self.params.get(name)
        return resolved

    def should_drain(self) -> bool:
        return False

    async def checkpoint(self, step: int, blob: dict[str, Any]) -> str:
        self.checkpoints.append((step, dict(blob)))
        return f"checkpoint://local/{step}"

    async def artifact(self, name: str, payload: Any) -> str:
        self.emitted_artifacts.append((name, payload))
        return f"artifact://local/{name}"


class DomainHandler:
    """Base class: validates inputs, executes, validates declared outputs."""

    name: str = ""
    description: str = ""
    outputs: tuple[str, ...] = ()
    required_inputs: tuple[str, ...] = ()
    required_any_of: tuple[tuple[str, ...], ...] = ()
    example_inputs: tuple[str, ...] = ()

    async def execute(self, step: StepDef, ctx: WorkflowContext) -> StepResult:
        try:
            inputs = ctx.resolve_inputs(step)
            inputs = {
                key: _resolve_step_refs(value, ctx)
                for key, value in inputs.items()
            }
        except Exception as exc:  # pragma: no cover - defensive boundary
            return StepResult(status="failed", error=f"input_resolution_failed: {exc}")
        for key in inputs:
            if key not in ALLOWED_TOKEN_INPUTS and SECRET_INPUT_KEY.search(str(key)):
                return StepResult(status="failed", error=f"secret input is not allowed: {key}")
        for key, value in step.args.items():
            inputs.setdefault(key, value)
        missing = [key for key in self.required_inputs if inputs.get(key) is None]
        for group in self.required_any_of:
            if not any(inputs.get(key) is not None for key in group):
                missing.append(" | ".join(group))
        if missing:
            return StepResult(
                status="failed",
                error=f"missing required inputs: {', '.join(sorted(missing))}",
            )
        try:
            result = self.run(ctx, inputs)
            if inspect.isawaitable(result):
                result = await result
        except ValueError as exc:
            return StepResult(status="failed", error=str(exc))
        except Exception as exc:
            ctx.log.exception("rnd handler %s failed", self.name)
            return StepResult(status="failed", error=f"{type(exc).__name__}: {exc}")
        if isinstance(result, StepResult):
            if result.status != "succeeded":
                return result
            provided = set(result.outputs)
        else:
            provided = set(result)
            result = StepResult(outputs=dict(result))
        absent = [output for output in self.outputs if output not in provided]
        if absent:
            return StepResult(
                status="failed",
                error=f"{self.name} did not produce declared outputs: {', '.join(absent)}",
            )
        return result

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any] | StepResult:
        raise NotImplementedError

    async def llm_text(self, ctx: WorkflowContext, prompt: str, fallback: str) -> str:
        """Use the domain model gateway when available; deterministic fallback otherwise."""
        llm = getattr(ctx, "llm", None)
        if llm is None:
            return fallback
        complete = getattr(llm, "complete", None) or getattr(llm, "chat", None)
        if complete is None:
            return fallback
        try:
            result = complete(prompt)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, str) and result.strip():
                return result
            if isinstance(result, dict):
                text = result.get("text") or result.get("content")
                if isinstance(text, str) and text.strip():
                    return text
        except Exception:
            ctx.log.warning("llm fallback used for %s", self.name)
        return fallback
