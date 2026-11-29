"""llm_infer: OpenAI-compatible inference through model-gateway, metered."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.step_handlers.base import (
    context_value,
    failure,
    resolved_inputs,
)

DEFAULT_MODEL = "deepseek-v4.1-flash-1017"


class LlmInferHandler:
    name = "llm_infer"

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            model = (
                inputs.get("model")
                or context_value(ctx, "model_alias", None)
                or getattr(getattr(ctx, "task", None), "model_alias", None)
                or DEFAULT_MODEL
            )
            messages = self._messages(inputs)
            budget = int(inputs.get("budget_tokens") or 0)
            response = await ctx.llm.chat(
                messages,
                str(model),
                temperature=float(inputs.get("temperature", 0.0)),
                max_tokens=inputs.get("max_tokens"),
            )
            usage = getattr(response, "usage", None)
            tokens = int(getattr(usage, "total_tokens", 0) or 0)
            # The workflow engine meters ``StepResult.tokens_used`` itself; the
            # handler must not record the same tokens twice (showback P2-2).
            if getattr(ctx, "usage_recorder", None) is None:
                ctx.record_usage(tokens=tokens, cpu_seconds=0.0)
            if budget and tokens > budget:
                return StepResult.fatal(
                    f"token budget exceeded: {tokens} > {budget}",
                    tokens=tokens,
                    budget=budget,
                )
            content = str(getattr(response, "content", ""))
            outputs: dict[str, Any] = {
                "completion": content,
                "tokens": tokens,
                "model": str(model),
            }
            artifacts: dict[str, str] = {}
            sink = getattr(ctx, "artifacts", None)
            if step.outputs and sink is not None and hasattr(sink, "put"):
                for name in step.outputs:
                    uri = await sink.put(name, content.encode("utf-8"))
                    artifacts[name] = uri
                    outputs[name] = uri
            return StepResult.ok(
                outputs,
                artifacts=artifacts,
                tokens_used=tokens,
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - classify gateway failures
            return failure(exc)

    @staticmethod
    def _messages(inputs: Mapping[str, Any]) -> list[dict[str, str]]:
        raw = inputs.get("messages")
        if isinstance(raw, list) and raw:
            return [
                {
                    "role": str(item.get("role", "user")),
                    "content": str(item.get("content", "")),
                }
                for item in raw
                if isinstance(item, Mapping)
            ]
        prompt = str(inputs.get("prompt") or "")
        attached = inputs.get("artifacts") or inputs.get("inputs") or []
        if isinstance(attached, (list, tuple)) and attached:
            references = ", ".join(str(item) for item in attached)
            prompt = f"{prompt}\n\n引用材料（只读引用，勿臆造）：{references}"
        if not prompt:
            raise FatalError("llm_infer requires prompt or messages")
        return [{"role": "user", "content": prompt}]