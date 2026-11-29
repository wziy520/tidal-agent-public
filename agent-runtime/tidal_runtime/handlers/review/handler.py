"""review handler: read-only evidence collection, PII redaction, no execution."""

from __future__ import annotations

import json
from typing import Any

from tidal.models import TaskType

from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.base import HandlerResult, HandlerStatus
from tidal_runtime.handlers.common import (
    redact_pii,
    stable_id,
    truncate,
)
from tidal_runtime.handlers.review import rules
from tidal_runtime.handlers.review.params import InputRef, ReviewParams

REPORT_NAMES = {
    "incident": "root-cause.md",
    "sast": "triage.md",
    "sql": "sql-review.md",
    "contract": "triage.md",
    "docs": "triage.md",
    "permission": "triage.md",
}
BATCH_SIZE = 100
MAX_EVIDENCE = 5000


class ReviewHandler:
    task_type = TaskType.REVIEW
    params_model = ReviewParams

    def validate_params(self, params: dict[str, Any]) -> ReviewParams:
        return ReviewParams.model_validate(params)

    async def run(self, ctx: Any, params: ReviewParams) -> HandlerResult:
        checkpoint = await ctx.resume()
        state = dict(checkpoint.data) if checkpoint else {}
        evidence = list(state.get("evidence", []))
        processed = set(state.get("processed_ids", []))
        findings = list(state.get("findings", []))
        if not evidence:
            evidence = await self._collect(ctx, params)
        batches = [
            evidence[index : index + BATCH_SIZE]
            for index in range(0, len(evidence), BATCH_SIZE)
        ]
        for index, batch in enumerate(batches):
            step = 2 + index
            ctx.checkpoint_boundary(step)
            if all(item["id"] in processed for item in batch):
                continue
            findings = self._analyse(params, evidence)
            await self._explain(ctx, batch)
            processed.update(item["id"] for item in batch)
            await ctx.checkpoint(
                step,
                {
                    "evidence": evidence,
                    "processed_ids": sorted(processed),
                    "findings": findings,
                },
            )
        if not batches:
            findings = self._analyse(params, evidence)
        return await self._finalize(ctx, params, evidence, findings)

    async def _collect(self, ctx: Any, params: ReviewParams) -> list[dict[str, Any]]:
        evidence: list[dict[str, Any]] = []
        seen: set[str] = set()
        for ref in params.inputs:
            text, source = await self._read_input(ctx, ref)
            if ref.redact:
                text = redact_pii(text)
            for line_no, line in enumerate(text.splitlines(), start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                item_id = stable_id(source, stripped)
                if item_id in seen:
                    continue
                seen.add(item_id)
                evidence.append(
                    {
                        "id": item_id,
                        "kind": ref.kind,
                        "source": source,
                        "line": line_no,
                        "quote": truncate(stripped, 200),
                    }
                )
                if len(evidence) >= MAX_EVIDENCE:
                    return evidence
        return evidence

    async def _read_input(self, ctx: Any, ref: InputRef) -> tuple[str, str]:
        if ref.mcp_tool is not None:
            if ref.mcp_tool not in ctx.task.allowed_mcp_tools:
                raise FatalError("mcp_tool_not_allowed")
            result = await ctx.mcp.call("default", ref.mcp_tool, {})
            return json.dumps(result, ensure_ascii=False, sort_keys=True), ref.mcp_tool
        from tidal_runtime.handlers.common import read_text

        return await read_text(ctx, str(ref.uri)), str(ref.uri)

    @staticmethod
    def _analyse(params: ReviewParams, evidence: list[dict[str, Any]]) -> list[dict[str, Any]]:
        texts = [item["quote"] for item in evidence]
        sources = sorted({item["source"] for item in evidence})
        if params.target == "sql":
            findings = rules.sql_findings(texts, sources)
        elif params.target == "sast":
            findings = rules.sast_findings(texts, sources)
        elif params.target == "incident":
            findings = rules.incident_findings(texts, sources, params.max_candidates)
        elif params.target == "contract":
            findings = rules.contract_findings(texts, sources)
        else:
            findings = []
        return rules.sort_findings(findings)

    @staticmethod
    async def _explain(ctx: Any, batch: list[dict[str, Any]]) -> None:
        messages = [
            {
                "role": "system",
                "content": "Explain the findings in one sentence. Never invent facts.",
            },
            {"role": "user", "content": json.dumps(batch[:10], ensure_ascii=False)},
        ]
        try:
            response = await ctx.llm.chat(messages, model=ctx.task.model_alias)
            ctx.record_usage(tokens=response.usage.total_tokens)
        except Exception:  # noqa: BLE001 - explanations are optional
            return

    async def _finalize(
        self,
        ctx: Any,
        params: ReviewParams,
        evidence: list[dict[str, Any]],
        findings: list[dict[str, Any]],
    ) -> HandlerResult:
        conclusion = "无法判定：未发现可用证据。" if not findings else "见下方候选与证据。"
        report = self._report(params, findings, evidence, conclusion)
        report_name = REPORT_NAMES[params.target]
        await ctx.artifacts.put(report_name, report.encode("utf-8"))
        await ctx.artifacts.put(
            "findings.json",
            json.dumps(findings, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        evidence_lines = "".join(
            json.dumps(item, ensure_ascii=False, sort_keys=True) + "\n"
            for item in evidence
        ).encode("utf-8")
        await ctx.artifacts.put("evidence.jsonl", evidence_lines)
        await ctx.artifacts.write_manifest(self.task_type.value)
        return HandlerResult(
            status=HandlerStatus.SUCCEEDED,
            summary={
                "target": params.target,
                "findings": len(findings),
                "evidence": len(evidence),
                "conclusion": conclusion,
            },
            artifacts=tuple(ctx.artifacts.files),
            tokens_used=ctx.usage.tokens,
            cpu_seconds=ctx.usage.cpu_seconds,
        )

    @staticmethod
    def _report(
        params: ReviewParams,
        findings: list[dict[str, Any]],
        evidence: list[dict[str, Any]],
        conclusion: str,
    ) -> str:
        lines = [f"# Review report: {params.target}", "", f"结论：{conclusion}", ""]
        if not findings:
            lines.append("_没有足够证据形成结论；平台不会编造发现。_")
            return "\n".join(lines) + "\n"
        for index, finding in enumerate(findings, start=1):
            lines.append(
                f"{index}. [{finding['severity']}] {finding['message']} "
                f"({finding['rule']})"
            )
            lines.append(f"   证据: {finding['evidence']}")
        if params.include_evidence:
            lines += ["", "## Evidence", f"- {len(evidence)} 条"]
        return "\n".join(lines) + "\n"