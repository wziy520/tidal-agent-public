"""Document, battery-cell and semiconductor domain handlers (US-327..332)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from domain_handlers.mfg.support import (
    DomainHandler,
    as_dict,
    as_float,
    as_int,
    as_records,
    as_text,
    ctx_param,
    fan_out_values,
    mean,
    narrative,
    percentile,
    pick,
    to_csv,
    to_json,
    to_markdown,
)


class MultilingualDraft(DomainHandler):
    name = "multilingual_draft"
    us = ("US-327",)
    required = ("source",)
    description = "8 语手册草稿、术语表约束与安全警告模板校验"

    async def run(self, inputs, ctx, step):
        source = as_dict(inputs.get("source"))
        sections = as_records(source.get("sections")) or as_records(inputs.get("source"))
        glossary_raw = inputs.get("glossary")
        glossary = as_dict(glossary_raw)
        terms = as_records(glossary.get("terms")) if glossary.get("terms") else as_records(glossary_raw)
        languages = [as_text(lang) for lang in fan_out_values(inputs, ctx, "languages", "target_languages")]
        if not languages:
            languages = ["en"]
        template = as_text(inputs.get("template", ""))
        term_map: dict[str, dict[str, str]] = {}
        for term in terms:
            key = as_text(pick(term, "term", "source", default=""))
            term_map[key] = {
                as_text(lang): as_text(value)
                for lang, value in as_dict(pick(term, "translation", "translations", default={})).items()
            }
        drafts: dict[str, list[dict[str, Any]]] = defaultdict(list)
        issues = []
        for section in sections:
            text = as_text(pick(section, "text", "content", default=""))
            is_warning = "warning" in text.lower() or "警告" in text
            if is_warning and not template:
                issues.append(
                    {
                        "section": as_text(pick(section, "id", default="")),
                        "term": "",
                        "issue": "warning_template_missing",
                        "action": "human_confirm",
                    }
                )
            for token in set(text.replace("，", " ").replace("。", " ").split()):
                if token not in term_map and token.isalpha() and len(token) > 2:
                    issues.append(
                        {
                            "section": as_text(pick(section, "id", default="")),
                            "term": token,
                            "issue": "unknown_term",
                            "action": "keep_source_and_confirm",
                        }
                    )
            for lang in languages:
                translated = text
                missing = []
                for term, translations in term_map.items():
                    if term and term in text:
                        target = translations.get(lang)
                        if target:
                            translated = translated.replace(term, target)
                        else:
                            missing.append(term)
                drafts[lang].append(
                    {
                        "section": as_text(pick(section, "id", default="")),
                        "text": translated,
                        "warning": is_warning,
                        "missing_terms": missing,
                    }
                )
        issue_rows = issues or [
            {"section": "", "term": "", "issue": "none", "action": ""}
        ]
        payload = {
            "languages": languages,
            "drafts": dict(drafts),
            "terminology_issues": issue_rows,
        }
        fallback = {
            "summary": f"drafted {len(languages)} languages; {len(issues)} terminology issues",
            "recommendations": ["unknown terms stay in source language until confirmed"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是技术文档本地化专家，安全警告必须匹配受控模板。",
            user=to_json(payload),
            fallback=fallback,
        )
        payload["narrative"] = note
        return [("drafts/", payload), ("terminology-issues.csv", to_csv(issue_rows))], tokens


class BomConsistencyCheck(DomainHandler):
    name = "bom_consistency_check"
    us = ("US-328",)
    required = ("bom",)
    description = "BOM/备件目录/电路图缺失、冗余、位号不一致三类核对"

    async def run(self, inputs, ctx, step):
        bom = as_records(inputs.get("bom"))
        catalog = as_records(inputs.get("catalog"))
        drawings = as_records(inputs.get("drawings"))
        bom_parts = {as_text(pick(item, "part", "part_number", default="")) for item in bom}
        catalog_map = {
            as_text(pick(item, "part", "part_number", default="")): item for item in catalog
        }
        drawing_map = {
            as_text(pick(item, "part", "part_number", default="")): as_text(
                pick(item, "drawing", "id", default="")
            )
            for item in drawings
        }
        rows = []
        for part in sorted(bom_parts - set(catalog_map)):
            bom_item = next(item for item in bom if as_text(pick(item, "part", default="")) == part)
            rows.append(
                {
                    "part": part,
                    "issue": "missing_spare",
                    "drawing": drawing_map.get(part, ""),
                    "safety_part": bool(pick(bom_item, "safety", default=False)),
                    "action": "after_sales_engineering_confirm",
                }
            )
        for part in sorted(set(catalog_map) - bom_parts):
            item = catalog_map[part]
            rows.append(
                {
                    "part": part,
                    "issue": "redundant_spare",
                    "drawing": "",
                    "safety_part": False,
                    "action": "mark_obsolete_with_replacement"
                    if as_text(pick(item, "status", default="active")) in {"obsolete", "eol"}
                    else "verify_catalog",
                }
            )
        for part in sorted(bom_parts & set(catalog_map)):
            item = catalog_map[part]
            catalog_drawing = as_text(pick(item, "drawing", default=""))
            bom_drawing = drawing_map.get(part, "")
            if catalog_drawing and bom_drawing and catalog_drawing != bom_drawing:
                rows.append(
                    {
                        "part": part,
                        "issue": "drawing_mismatch",
                        "drawing": f"{bom_drawing}!={catalog_drawing}",
                        "safety_part": bool(pick(item, "safety", default=False)),
                        "action": "verify_with_drawing_index",
                    }
                )
            if as_text(pick(item, "status", default="active")) in {"obsolete", "eol"}:
                rows.append(
                    {
                        "part": part,
                        "issue": "obsolete_spare",
                        "drawing": catalog_drawing,
                        "safety_part": bool(pick(item, "safety", default=False)),
                        "action": f"replacement={as_text(pick(item, 'replacement', default='none'))}",
                    }
                )
        if not rows:
            rows = [{"part": "", "issue": "none", "drawing": "", "safety_part": False, "action": ""}]
        fallback = {
            "summary": f"{len(rows)} BOM/spare inconsistencies",
            "recommendations": ["safety parts require after-sales engineering confirmation"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是备件目录与 BOM 一致性审核专家。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("bom-spare-gap.xlsx", to_csv(rows))], tokens


class ExperimentDataClean(DomainHandler):
    name = "experiment_data_clean"
    us = ("US-329",)
    required = ("raw",)
    description = "电芯实验数据清洗、异常标记与配方性能对比（不插值）"

    async def run(self, inputs, ctx, step):
        raw = as_records(inputs.get("raw"))
        metrics = [as_text(m) for m in (inputs.get("metrics") or ["capacity", "resistance", "cycle", "rate"])]
        no_interp = bool(inputs.get("no_interp", True))
        by_formula: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in raw:
            by_formula[as_text(pick(record, "formula", "formula_id", default=""))].append(record)
        rows = []
        flags = []
        for formula, records in sorted(by_formula.items()):
            missing_process = [
                as_text(pick(record, "batch", "id", default=""))
                for record in records
                if pick(record, "process_temp", "process_parameter", default=None) is None
            ]
            if missing_process:
                flags.append(
                    {
                        "formula": formula,
                        "issue": "missing_process_parameter",
                        "batches": missing_process,
                        "comparable": False,
                        "interpolated": False,
                    }
                )
            for metric in metrics:
                values = [as_float(pick(record, metric, default=0.0)) for record in records]
                if not values:
                    continue
                q1, q3 = percentile(values, 25), percentile(values, 75)
                iqr = q3 - q1
                outliers = [
                    value for value in values if iqr and (value < q1 - 1.5 * iqr or value > q3 + 1.5 * iqr)
                ]
                clean = [value for value in values if value not in outliers]
                rows.append(
                    {
                        "formula": formula,
                        "metric": metric,
                        "n": len(values),
                        "mean_clean": round(mean(clean), 4) if clean else None,
                        "outliers": len(outliers),
                        "missing_process_batches": len(missing_process),
                        "comparable": not missing_process,
                        "interpolated": False if no_interp else False,
                    }
                )
                if outliers:
                    flags.append(
                        {
                            "formula": formula,
                            "metric": metric,
                            "issue": "outlier",
                            "outliers": outliers,
                            "comparable": not missing_process,
                        }
                    )
        fallback = {
            "summary": f"{len(rows)} formula/metric comparisons; missing process parameters are not interpolated",
            "recommendations": ["confirm raw process parameters before comparing formula performance"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是电芯实验数据分析专家，缺关键工艺参数标不可比且不插值。",
            user=to_json({"rows": rows, "flags": flags}),
            fallback=fallback,
        )
        return [
            ("formula-compare.xlsx", to_csv(rows)),
            ("quality-flags.json", {"flags": flags, "narrative": note}),
        ], tokens


class FaReportGen(DomainHandler):
    name = "fa_report_gen"
    us = ("US-330",)
    required = ("records",)
    description = "失效电芯多源时间线与根因候选（≥min_rc，不判责）"

    CANDIDATES = (
        ("process", "工序参数漂移或窗口越界"),
        ("material", "来料/材料批次异常"),
        ("design", "设计与工艺窗口不匹配"),
        ("handling", "周转/装配损伤"),
        ("usage", "测试或使用条件超限"),
    )

    async def run(self, inputs, ctx, step):
        records = as_records(inputs.get("records"))
        min_rc = as_int(inputs.get("min_rc") or ctx_param(ctx, "min_root_causes", 3), 3)
        candidate_rows = []
        report_lines = ["# 失效电芯 FA 报告", ""]
        for record in records:
            sample = as_text(pick(record, "id", "sample_id", default=""))
            safety = bool(pick(record, "safety", "safety_relevant", default=False))
            timeline = sorted(as_records(pick(record, "timeline", default=[])), key=lambda r: as_text(pick(r, "ts", default="")))
            evidence = {
                "process": as_text(pick(record, "process", "process_temp", default="")),
                "material": as_text(pick(record, "material", "lot", default="")),
                "design": as_text(pick(record, "design", "design_revision", default="")),
                "handling": as_text(pick(record, "handling", "transport", default="")),
                "usage": as_text(pick(record, "usage", "cycle", "test_condition", default="")),
            }
            candidates = []
            for category, description in self.CANDIDATES:
                if evidence[category] or len(candidates) < min_rc:
                    candidates.append(
                        {
                            "sample": sample,
                            "category": category,
                            "candidate": description,
                            "evidence": evidence[category] or "insufficient_explicit_evidence",
                            "confidence": 0.7 if evidence[category] else 0.4,
                            "review": "three_party" if safety else "standard",
                        }
                    )
            candidate_rows.extend(candidates)
            report_lines.extend(
                [
                    f"## {sample}",
                    f"- 安全失效：{'是' if safety else '否'}",
                    f"- 时间线：{to_json(timeline)}",
                    f"- 根因候选：{len(candidates)}",
                    "- 声明：不判定责任，涉工艺参数附工序与窗口。",
                    "",
                ]
            )
        fallback = {
            "summary": f"{len(candidate_rows)} root-cause candidates for {len(records)} samples",
            "recommendations": ["safety failures require three-party review; do not assign liability"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是电芯失效分析专家，每样本至少给出 min_rc 个根因候选，不判责。",
            user=to_json(candidate_rows[:15]),
            fallback=fallback,
        )
        report_lines.append(f"> {note.get('summary', '')}")
        return [
            ("fa-report.md", "\n".join(report_lines) + "\n"),
            ("root-cause-candidates.csv", to_csv(candidate_rows)),
        ], tokens


class DrcDftTriage(DomainHandler):
    name = "drc_dft_triage"
    us = ("US-331",)
    required = ("drc",)
    description = "DRC/DFT 报告按规则/区域/严重度聚合、waiver 归已豁免、Top N"

    async def run(self, inputs, ctx, step):
        drc = as_records(inputs.get("drc"))
        vectors = as_records(inputs.get("vectors"))
        waivers = as_records(inputs.get("waivers"))
        top_n = as_int(inputs.get("top_n") or 30, 30)
        waiver_keys = {
            (as_text(pick(w, "rule", default="")), as_text(pick(w, "region", default="")))
            for w in waivers
        }
        groups: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
        for record in drc:
            rule = as_text(pick(record, "rule", "check", default=""))
            region = as_text(pick(record, "region", "area", default=""))
            severity = as_text(pick(record, "severity", default="major")).lower()
            groups[(rule, region, severity)].append(record)
        rows = []
        for (rule, region, severity), members in groups.items():
            waived = (rule, region) in waiver_keys
            rows.append(
                {
                    "rule": rule,
                    "region": region,
                    "severity": severity,
                    "count": sum(as_int(pick(m, "count", default=1), 1) for m in members),
                    "status": "waived" if waived else "open",
                }
            )
        rows.sort(key=lambda row: (row["status"] == "waived", -row["count"], row["rule"]))
        rows = rows[:top_n]
        vector_rows = []
        for vector in vectors:
            coverage = as_float(pick(vector, "coverage", default=0.0))
            faults = as_int(pick(vector, "faults", "uncovered_faults", default=0), 0)
            vector_rows.append(
                {
                    "vector": as_text(pick(vector, "id", "vector", default="")),
                    "coverage": coverage,
                    "faults": faults,
                    "status": "pass" if coverage >= 0.9 and faults == 0 else "review",
                }
            )
        fallback = {
            "summary": f"{sum(1 for r in rows if r['status'] == 'open')} open DRC groups; no GDS/netlist generated",
            "recommendations": ["waived items remain excluded from triage order"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是芯片物理验证/DFT 审核专家，不接收 GDS 或生成网表。",
            user=to_json({"drc": rows, "vectors": vector_rows}),
            fallback=fallback,
        )
        md = to_markdown(
            "DRC/DFT 分诊",
            {"摘要": note.get("summary", ""), "Top 规则": rows, "向量审查": vector_rows},
        )
        return [("drc-triage.md", md), ("vector-review.csv", to_csv(vector_rows))], tokens