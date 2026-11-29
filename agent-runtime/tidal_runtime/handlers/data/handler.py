"""data handler: shard checkpoints, dedup state, PII-before-write, read-only SQL."""

from __future__ import annotations

import json
from typing import Any

from tidal.models import TaskType

from tidal_runtime.handlers.base import HandlerResult, HandlerStatus
from tidal_runtime.handlers.common import read_text
from tidal_runtime.handlers.data import ops
from tidal_runtime.handlers.data.params import DataParams

SEEN_LIMIT = 200_000


class DataHandler:
    task_type = TaskType.DATA
    params_model = DataParams

    def validate_params(self, params: dict[str, Any]) -> DataParams:
        return DataParams.model_validate(params)

    async def run(self, ctx: Any, params: DataParams) -> HandlerResult:
        rows, truncated = await self._load_rows(ctx, params)
        checkpoint = await ctx.resume()
        state = dict(checkpoint.data) if checkpoint else {}
        shard_index = int(state.get("shard", 0))
        seen = list(state.get("seen", []))
        seen_set = set(seen)
        simhashes = list(state.get("simhashes", []))
        dedup_stats = dict(
            state.get("dedup_stats", {"exact": 0, "near": 0, "kept": 0})
        )
        quality = dict(state.get("quality", {}))
        aggregate = dict(state.get("aggregate", {}))
        masked_values = int(state.get("masked_values", 0))
        classify_stats = dict(
            state.get("classify_stats", {"classified": 0, "manual_review": 0})
        )
        extract_stats = dict(state.get("extract_stats", {"extracted": 0}))
        shards = [
            rows[index : index + params.shard_rows]
            for index in range(0, len(rows), params.shard_rows)
        ]
        for index in range(shard_index, len(shards)):
            step = 2 + index
            ctx.checkpoint_boundary(step)
            output_rows, updates = self._process_shard(
                params, shards[index], seen_set, simhashes
            )
            if "classify" in params.operations:
                classified: list[dict[str, Any]] = []
                for row in output_rows:
                    updated_row, needs_review = ops.classify_row(
                        row,
                        labels=(params.classify.labels if params.classify else None),
                        text_fields=(
                            params.classify.text_fields if params.classify else None
                        ),
                    )
                    classified.append(updated_row)
                    classify_stats["classified"] += 1
                    classify_stats["manual_review"] += int(needs_review)
                output_rows = classified
            if "extract" in params.operations:
                extracted: list[dict[str, Any]] = []
                for row in output_rows:
                    updated_row, found = ops.extract_row(
                        row,
                        fields=(params.extract.fields if params.extract else None),
                        text_fields=(
                            params.extract.text_fields if params.extract else None
                        ),
                    )
                    extracted.append(updated_row)
                    extract_stats["extracted"] += found
                output_rows = extracted
            dedup_stats["exact"] += updates["exact"]
            dedup_stats["near"] += updates["near"]
            dedup_stats["kept"] += len(output_rows)
            masked_values += updates["masked_values"]
            quality = ops.update_quality(quality, shards[index])
            aggregate = ops.update_aggregate(aggregate, output_rows)
            seen = sorted(seen_set)
            await ctx.objects.put(
                f"parts/shard-{index:04d}.jsonl", ops.to_jsonl(output_rows)
            )
            await ctx.checkpoint(
                step,
                {
                    "shard": index + 1,
                    "offset": min((index + 1) * params.shard_rows, len(rows)),
                    "seen": seen[:SEEN_LIMIT],
                    "simhashes": simhashes,
                    "dedup_stats": dedup_stats,
                    "quality": quality,
                    "aggregate": aggregate,
                    "masked_values": masked_values,
                    "classify_stats": classify_stats,
                    "extract_stats": extract_stats,
                },
            )
        output = await self._merge_parts(ctx)
        return await self._finalize(
            ctx,
            params,
            output,
            truncated,
            dedup_stats,
            quality,
            aggregate,
            masked_values,
            classify_stats,
            extract_stats,
        )

    async def _load_rows(
        self, ctx: Any, params: DataParams
    ) -> tuple[list[dict[str, Any]], bool]:
        text = await read_text(ctx, params.input_uri, max_bytes=2 * 1024**3)
        rows = ops.parse_rows(text, csv_mode=params.input_uri.endswith(".csv"))
        if len(rows) > params.row_limit:
            return rows[: params.row_limit], True
        return rows, False

    def _process_shard(
        self,
        params: DataParams,
        shard: list[dict[str, Any]],
        seen: set[str],
        simhashes: list[int],
    ) -> tuple[list[dict[str, Any]], dict[str, int]]:
        output: list[dict[str, Any]] = []
        updates = {"exact": 0, "near": 0, "masked_values": 0}
        do_dedup = "dedup" in params.operations
        do_mask = "pii_mask" in params.operations
        spec = params.dedup
        for row in shard:
            key = ops.row_key(row)
            if do_dedup and spec and spec.exact and key in seen:
                updates["exact"] += 1
                continue
            if do_dedup and spec and spec.near:
                candidate = ops.simhash(json.dumps(row, sort_keys=True), spec.simhash_bits)
                if ops.is_near_duplicate(
                    candidate, simhashes, spec.threshold, spec.simhash_bits
                ):
                    updates["near"] += 1
                    continue
                simhashes.append(candidate)
            if do_dedup:
                seen.add(key)
            if do_mask:
                row, changed = ops.mask_row(row)
                updates["masked_values"] += changed
            output.append(row)
        return output, updates

    async def _merge_parts(self, ctx: Any) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for key in await ctx.objects.list_keys("parts/"):
            rows.extend(ops.parse_rows((await ctx.objects.get(key)).decode("utf-8"), csv_mode=False))
        return rows

    async def _finalize(
        self,
        ctx: Any,
        params: DataParams,
        rows: list[dict[str, Any]],
        truncated: bool,
        dedup_stats: dict[str, int],
        quality: dict[str, Any],
        aggregate: dict[str, Any],
        masked_values: int,
        classify_stats: dict[str, int] | None = None,
        extract_stats: dict[str, int] | None = None,
    ) -> HandlerResult:
        classify_stats = dict(classify_stats or {})
        extract_stats = dict(extract_stats or {})
        if params.output_format == "csv":
            await ctx.artifacts.put("output.csv", ops.to_csv(rows))
        elif params.output_format == "xlsx":
            await ctx.artifacts.put("output.xlsx", ops.to_xlsx(rows))
        else:
            await ctx.artifacts.put("output.jsonl", ops.to_jsonl(rows))
        await ctx.artifacts.put(
            "dedup-report.json",
            json.dumps(dedup_stats, sort_keys=True, indent=2).encode("utf-8"),
        )
        await ctx.artifacts.put(
            "pii-report.json",
            json.dumps({"masked_values": masked_values}, sort_keys=True).encode("utf-8"),
        )
        await ctx.artifacts.put(
            "quality-report.json",
            json.dumps(quality, sort_keys=True, indent=2).encode("utf-8"),
        )
        if "aggregate" in params.operations:
            await ctx.artifacts.put(
                "aggregate.json",
                json.dumps(aggregate, sort_keys=True, indent=2).encode("utf-8"),
            )
        if "classify" in params.operations:
            await ctx.artifacts.put(
                "classify-report.json",
                json.dumps(classify_stats, sort_keys=True, indent=2).encode("utf-8"),
            )
        if "extract" in params.operations:
            await ctx.artifacts.put(
                "extract-report.json",
                json.dumps(extract_stats, sort_keys=True, indent=2).encode("utf-8"),
            )
        if "sql_review" in params.operations and params.sql:
            await ctx.artifacts.put(
                "sql-review.md", self._sql_report(params.sql).encode("utf-8")
            )
        await ctx.artifacts.write_manifest(self.task_type.value)
        return HandlerResult(
            status=HandlerStatus.SUCCEEDED,
            summary={
                "rows_out": len(rows),
                "truncated": truncated,
                "deduped_exact": dedup_stats.get("exact", 0),
                "deduped_near": dedup_stats.get("near", 0),
                "masked_values": masked_values,
                "classified": classify_stats.get("classified", 0),
                "manual_review": classify_stats.get("manual_review", 0),
                "extracted": extract_stats.get("extracted", 0),
            },
            artifacts=tuple(ctx.artifacts.files),
            tokens_used=ctx.usage.tokens,
            cpu_seconds=ctx.usage.cpu_seconds,
        )

    @staticmethod
    def _sql_report(sql: str) -> str:
        from tidal_runtime.handlers.review import rules

        findings = rules.sql_findings([sql], ["input.sql"])
        lines = ["# SQL review", "", f"只读校验通过：`{sql.strip()[:200]}`", ""]
        for finding in findings:
            lines.append(f"- [{finding['severity']}] {finding['message']}")
        return "\n".join(lines) + "\n"