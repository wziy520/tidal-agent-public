"""doc handler: outline/checkpoint per section with mandatory citations."""

from __future__ import annotations

import json
from typing import Any

from tidal.models import TaskType

from tidal_runtime.handlers.base import HandlerResult, HandlerStatus
from tidal_runtime.handlers.common import (
    keyword_score,
    sentences,
    truncate,
)
from tidal_runtime.handlers.doc.extract import extract_text, render_docx
from tidal_runtime.handlers.doc.params import DocParams

TEMPLATE_SECTIONS = {
    "prd": ["背景与目标", "用户与场景", "功能需求", "非功能需求", "验收标准", "风险与待确认"],
    "api_docs": ["变更摘要", "接口详情", "兼容性", "示例", "迁移指南"],
    "table_docs": ["表概览", "字段说明", "血缘与上下游", "质量规则"],
    "runbook": ["概述", "前置条件", "操作步骤", "验证与回滚", "故障处理"],
    "reply_draft": ["问题摘要", "排查结论", "回复草稿", "后续动作"],
}
MAX_SOURCE_BYTES = 50 * 1024 * 1024


class DocHandler:
    task_type = TaskType.DOC
    params_model = DocParams

    def validate_params(self, params: dict[str, Any]) -> DocParams:
        return DocParams.model_validate(params)

    async def run(self, ctx: Any, params: DocParams) -> HandlerResult:
        sources = await self._load_sources(ctx, params)
        checkpoint = await ctx.resume()
        state = dict(checkpoint.data) if checkpoint else {}
        done: dict[str, str] = dict(state.get("done", {}))
        citations: dict[str, list[dict[str, str]]] = dict(state.get("citations", {}))
        sections = list(state.get("outline") or self._outline(params))
        if "outline" not in state:
            ctx.checkpoint_boundary(1)
            await ctx.checkpoint(
                1, {"outline": sections, "done": done, "citations": citations}
            )
        for index, section in enumerate(sections):
            step = 3 + index
            ctx.checkpoint_boundary(step)
            if section in done:
                continue
            text, section_citations = await self._write_section(
                ctx, params, sources, section
            )
            done[section] = text
            citations[section] = section_citations
            await ctx.checkpoint(
                step,
                {"outline": sections, "done": done, "citations": citations},
            )
        ctx.checkpoint_boundary(3 + len(sections))
        return await self._finalize(ctx, params, sources, sections, done, citations)

    async def _load_sources(
        self, ctx: Any, params: DocParams
    ) -> list[dict[str, Any]]:
        loaded: list[dict[str, Any]] = []
        for source in params.sources:
            data = await ctx.objects.get_uri(source.uri)
            if len(data) > MAX_SOURCE_BYTES:
                from tidal_runtime.errors import FatalError

                raise FatalError("source_too_large")
            text = extract_text(source.media_type, data)
            loaded.append(
                {
                    "name": source.name,
                    "uri": source.uri,
                    "media_type": source.media_type,
                    "classification": source.classification,
                    "chars": len(text),
                    "text": text,
                }
            )
        return loaded

    @staticmethod
    def _outline(params: DocParams) -> list[str]:
        base = list(TEMPLATE_SECTIONS[params.template])
        for section in params.sections:
            if section not in base:
                base.append(section)
        return base

    async def _write_section(
        self,
        ctx: Any,
        params: DocParams,
        sources: list[dict[str, Any]],
        section: str,
    ) -> tuple[str, list[dict[str, str]]]:
        snippets = self._snippets(section, sources)
        fallback_citations = [
            {"source": source["name"], "quote": truncate(source["text"], 120)}
            for source in sources
        ]
        section_citations = snippets or fallback_citations
        llm_text = await self._try_llm(ctx, params, section, snippets)
        if llm_text is not None:
            text, cites = llm_text
            return text, cites
        if snippets:
            body = "\n\n".join(
                f"> {item['quote']}\n\n（来源：{item['source']}）" for item in snippets
            )
            return f"## {section}\n\n{body}", section_citations
        return (
            f"## {section}\n\n源材料中未找到与该章节直接相关的内容。",
            section_citations,
        )

    @staticmethod
    def _snippets(
        section: str, sources: list[dict[str, Any]]
    ) -> list[dict[str, str]]:
        scored: list[tuple[int, str, str]] = []
        for source in sources:
            for sentence in sentences(source["text"]):
                score = keyword_score(section, sentence)
                scored.append((score, source["name"], truncate(sentence, 200)))
        scored.sort(key=lambda item: (-item[0], item[1]))
        selected = [item for item in scored if item[0] > 0][:3]
        if not selected and scored:
            selected = [scored[0]]
        return [{"source": name, "quote": quote} for _score, name, quote in selected]

    async def _try_llm(
        self,
        ctx: Any,
        params: DocParams,
        section: str,
        snippets: list[dict[str, str]],
    ) -> tuple[str, list[dict[str, str]]] | None:
        allowed = {snippet["source"] for snippet in snippets}
        messages = [
            {
                "role": "system",
                "content": (
                    'Reply ONLY JSON: {"text": str, "citations": '
                    '[{"source": str, "quote": str}]}. Cite only provided sources.'
                ),
            },
            {
                "role": "user",
                "content": json.dumps(
                    {"section": section, "snippets": snippets, "max_chars": 4000},
                    ensure_ascii=False,
                ),
            },
        ]
        try:
            response = await ctx.llm.chat(messages, model=ctx.task.model_alias)
            ctx.record_usage(tokens=response.usage.total_tokens)
            payload = json.loads(response.content)
        except Exception:  # noqa: BLE001 - LLM output is optional
            return None
        text = str(payload.get("text", "")).strip()
        raw_citations = payload.get("citations") or []
        citations = [
            {"source": str(item.get("source", "")), "quote": truncate(str(item.get("quote", "")), 200)}
            for item in raw_citations
            if isinstance(item, dict) and item.get("source") in allowed
        ]
        if not text or not citations:
            return None
        return f"## {section}\n\n{text}", citations

    async def _finalize(
        self,
        ctx: Any,
        params: DocParams,
        sources: list[dict[str, Any]],
        sections: list[str],
        done: dict[str, str],
        citations: dict[str, list[dict[str, str]]],
    ) -> HandlerResult:
        title = f"# {params.template}"
        body = "\n\n".join(done.get(section, "") for section in sections)
        document = f"{title}\n\n{body}\n"
        await ctx.artifacts.put("output.md", document.encode("utf-8"))
        if "docx" in params.output_formats:
            await ctx.artifacts.put("output.docx", render_docx(document))
        if "yaml" in params.output_formats:
            await ctx.artifacts.put("output.yaml", document.encode("utf-8"))
        await ctx.artifacts.put(
            "outline.json",
            json.dumps(sections, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        await ctx.artifacts.put(
            "citations.json",
            json.dumps(citations, ensure_ascii=False, indent=2, sort_keys=True).encode(
                "utf-8"
            ),
        )
        source_meta = [
            {key: value for key, value in source.items() if key != "text"}
            for source in sources
        ]
        await ctx.artifacts.put(
            "sources.json",
            json.dumps(source_meta, ensure_ascii=False, indent=2).encode("utf-8"),
        )
        await ctx.artifacts.write_manifest(self.task_type.value)
        return HandlerResult(
            status=HandlerStatus.SUCCEEDED,
            summary={
                "template": params.template,
                "sections": len(sections),
                "sources": len(sources),
                "chars": len(document),
            },
            artifacts=tuple(ctx.artifacts.files),
            tokens_used=ctx.usage.tokens,
            cpu_seconds=ctx.usage.cpu_seconds,
        )