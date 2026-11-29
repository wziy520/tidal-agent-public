"""code_eval handler: shard-level checkpoints and idempotent sample evaluation."""

from __future__ import annotations

import ast
import json
from typing import Any

from tidal.models import TaskType

from tidal_runtime.handlers.base import HandlerResult, HandlerStatus
from tidal_runtime.handlers.code_eval.params import CodeEvalParams
from tidal_runtime.handlers.common import parse_jsonl, read_text

MAX_LATENCY_MS = 60_000


class CodeEvalHandler:
    task_type = TaskType.CODE_EVAL
    params_model = CodeEvalParams

    def validate_params(self, params: dict[str, Any]) -> CodeEvalParams:
        return CodeEvalParams.model_validate(params)

    async def run(self, ctx: Any, params: CodeEvalParams) -> HandlerResult:
        samples, skipped_unknown = await self._load_samples(ctx, params)
        matrix = self._matrix(samples, params.prompt_versions)
        checkpoint = await ctx.resume()
        state = dict(checkpoint.data) if checkpoint else {}
        results: list[dict[str, Any]] = list(state.get("results", []))
        completed = set(state.get("completed_samples", []))
        cursor = int(state.get("cursor", 0))
        shards = [
            matrix[index : index + params.shard_size]
            for index in range(0, len(matrix), params.shard_size)
        ]
        for shard_index in range(cursor, len(shards)):
            step = 2 + shard_index
            ctx.checkpoint_boundary(step)
            for item in shards[shard_index]:
                if item["id"] in completed:
                    continue
                result = await self._evaluate(ctx, params, item)
                results.append(result)
                completed.add(item["id"])
            await ctx.checkpoint(
                step,
                {
                    "results": results,
                    "completed_samples": sorted(completed),
                    "cursor": shard_index + 1,
                },
            )
        return await self._finalize(ctx, params, results, skipped_unknown)

    async def _load_samples(
        self, ctx: Any, params: CodeEvalParams
    ) -> tuple[list[dict[str, Any]], int]:
        rows: list[dict[str, Any]] = []
        if params.dataset_uri:
            rows = parse_jsonl(await read_text(ctx, params.dataset_uri))
        elif params.prompt_versions:
            rows = [{"id": version, "prompt": version} for version in params.prompt_versions]
        if len(rows) > params.max_samples:
            from tidal_runtime.errors import FatalError

            raise FatalError("dataset_exceeds_max_samples")
        known = [row for row in rows if row.get("known", True) and row.get("id")]
        return known, len(rows) - len(known)

    @staticmethod
    def _matrix(
        samples: list[dict[str, Any]], prompt_versions: list[str]
    ) -> list[dict[str, Any]]:
        matrix: list[dict[str, Any]] = []
        for sample in samples:
            if not prompt_versions:
                matrix.append({"id": str(sample["id"]), "sample": sample, "prompt_version": None})
                continue
            for version in prompt_versions:
                matrix.append(
                    {
                        "id": f"{version}:{sample['id']}",
                        "sample": sample,
                        "prompt_version": version,
                    }
                )
        return matrix

    async def _evaluate(
        self, ctx: Any, params: CodeEvalParams, item: dict[str, Any]
    ) -> dict[str, Any]:
        sample = item["sample"]
        if params.suite == "static_gate":
            score = 1 if self._compiles(sample) else 0
        elif params.suite == "flaky_triage":
            score = 1 if self._flaky_verdict(sample) == "consistent_pass" else 0
        elif params.suite == "contract_test":
            score = 1 if self._contract_compatible(sample) else 0
        else:
            score = await self._model_score(ctx, params, item)
        return {
            "id": item["id"],
            "sample_id": str(sample.get("id", "")),
            "prompt_version": item["prompt_version"],
            "score": score,
            "expected": sample.get("expected"),
            "latency_ms": int(sample.get("latency_ms", 0)),
            "flaky_verdict": self._flaky_verdict(sample),
        }

    @staticmethod
    def _compiles(sample: dict[str, Any]) -> bool:
        source = str(sample.get("text") or sample.get("prompt") or "")
        try:
            ast.parse(source)
        except SyntaxError:
            return False
        return True

    @staticmethod
    def _flaky_verdict(sample: dict[str, Any]) -> str:
        runs = sample.get("runs") or []
        unique = set(runs)
        if not runs:
            return "unknown"
        if len(unique) == 1:
            return "consistent_pass" if runs[0] in ("PASS", "pass", True) else "consistent_fail"
        return "flaky"

    @staticmethod
    def _contract_compatible(sample: dict[str, Any]) -> bool:
        before = sample.get("before") or {}
        after = sample.get("after") or {}
        required_before = set(before.get("required", []))
        required_after = set(after.get("required", []))
        return required_before <= required_after

    async def _model_score(
        self, ctx: Any, params: CodeEvalParams, item: dict[str, Any]
    ) -> int:
        sample = item["sample"]
        prompt = str(sample.get("prompt") or sample.get("text") or "")
        messages = [
            {
                "role": "system",
                "content": 'Score the sample. Reply ONLY JSON: {"score": 0|1}.',
            },
            {"role": "user", "content": prompt[:8000]},
        ]
        try:
            response = await ctx.llm.chat(messages, model=params.model_alias)
            ctx.record_usage(tokens=response.usage.total_tokens)
            payload = json.loads(response.content)
            return 1 if int(payload.get("score", 0)) >= 1 else 0
        except Exception:  # noqa: BLE001 - malformed model output scores zero
            return 0

    async def _finalize(
        self,
        ctx: Any,
        params: CodeEvalParams,
        results: list[dict[str, Any]],
        skipped_unknown: int,
    ) -> HandlerResult:
        metrics = self._metrics(results, params.metrics)
        samples_jsonl = "".join(
            json.dumps(row, sort_keys=True, ensure_ascii=False) + "\n"
            for row in results
        ).encode("utf-8")
        report = {
            "suite": params.suite,
            "metrics": metrics,
            "total": len(results),
            "skipped_unknown": skipped_unknown,
            "shard_size": params.shard_size,
        }
        await ctx.artifacts.put(
            "metrics.json",
            json.dumps(metrics, sort_keys=True, indent=2).encode("utf-8"),
        )
        await ctx.artifacts.put(
            "report.json", json.dumps(report, sort_keys=True, indent=2).encode("utf-8")
        )
        await ctx.artifacts.put("samples.jsonl", samples_jsonl)
        comparison = self._comparison(metrics)
        await ctx.artifacts.put("comparison.md", comparison.encode("utf-8"))
        card = {
            "model_alias": params.model_alias,
            "prompt_versions": params.prompt_versions,
            "dataset_uri": params.dataset_uri,
            "suite": params.suite,
            "shard_size": params.shard_size,
        }
        await ctx.artifacts.put(
            "experiment_card.json",
            json.dumps(card, sort_keys=True, indent=2).encode("utf-8"),
        )
        await ctx.artifacts.write_manifest(self.task_type.value)
        return HandlerResult(
            status=HandlerStatus.SUCCEEDED,
            summary=report,
            artifacts=tuple(ctx.artifacts.files),
            tokens_used=ctx.usage.tokens,
            cpu_seconds=ctx.usage.cpu_seconds,
        )

    @staticmethod
    def _metrics(results: list[dict[str, Any]], names: list[str]) -> dict[str, float]:
        if not results:
            return {name: 0.0 for name in names}
        scores = [float(row.get("score", 0)) for row in results]
        accuracy = sum(scores) / len(scores)
        metrics: dict[str, float] = {}
        for name in names:
            if name == "accuracy" or name == "f1":
                metrics[name] = round(accuracy, 6)
            elif name == "p95_latency":
                latencies = sorted(float(row.get("latency_ms", 0)) for row in results)
                index = min(len(latencies) - 1, int(0.95 * len(latencies)))
                metrics[name] = latencies[index]
            else:
                metrics[name] = round(accuracy, 6)
        return metrics

    @staticmethod
    def _comparison(metrics: dict[str, float]) -> str:
        lines = ["# Evaluation comparison", "", "| metric | value |", "|---|---|"]
        lines += [f"| {name} | {value} |" for name, value in sorted(metrics.items())]
        return "\n".join(lines) + "\n"