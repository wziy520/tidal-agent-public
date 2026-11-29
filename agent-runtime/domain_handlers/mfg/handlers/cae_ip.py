"""CAE, benchmarking and IP domain handlers (US-320..325, US-308, US-350, US-366)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from domain_handlers.mfg.support import (
    DomainHandler,
    DomainInputError,
    as_dict,
    as_float,
    as_int,
    as_records,
    as_text,
    jaccard,
    mean,
    narrative,
    percentile,
    pick,
    risk_band,
    to_csv,
    to_json,
    to_markdown,
)


class BenchmarkMatrix(DomainHandler):
    name = "benchmark_matrix"
    us = ("US-320", "US-366", "US-308", "US-350")
    required = ("profile",)
    description = "NVH/产品/轻量化/精益多源对标、分位与合规过滤"

    DEFAULTS = {
        "nvh": (("benchmark.xlsx", "targets.md")),
        "product": (("benchmark.xlsx", "config-options.json")),
        "lightweight_case": (("case-reuse.xlsx", "case-reuse.json")),
        "lean_case": (("lean-cases.xlsx", "lean-cases.json")),
    }

    async def run(self, inputs, ctx, step):
        profile = as_text(inputs.get("profile", "product"))
        competitors = as_records(inputs.get("competitors"))
        cases = as_records(inputs.get("cases"))
        internal = as_records(inputs.get("internal"))
        dimensions = [as_text(d) for d in (inputs.get("dimensions") or [])]
        conditions = [as_text(c) for c in (inputs.get("conditions") or [])]
        percentiles = [as_int(p) for p in (inputs.get("percentiles") or [5, 50, 95])]
        license_required = bool(inputs.get("license_filter", inputs.get("source_license_required", False)))
        scope = as_text(inputs.get("scope", "project"))
        records = competitors or cases
        compliant, excluded = [], []
        for record in records:
            if license_required and not bool(pick(record, "source_license", "licensed", default=False)):
                excluded.append(as_text(pick(record, "id", "source", default="unknown")))
            else:
                compliant.append(record)
        rows: list[dict[str, Any]] = []
        if profile == "nvh":
            grouped: dict[str, list[float]] = defaultdict(list)
            for record in compliant:
                condition = as_text(pick(record, "condition", default=conditions[0] if conditions else "idle"))
                grouped[condition].append(as_float(pick(record, "value", "db", default=0.0)))
            internal_by_condition = {
                as_text(pick(record, "condition", default="idle")): as_float(pick(record, "value", default=0.0))
                for record in internal
            }
            for condition, values in sorted(grouped.items()):
                row = {"condition": condition, "competitors": len(values)}
                for pct in percentiles:
                    row[f"p{pct}"] = round(percentile(values, pct), 2)
                row["internal"] = internal_by_condition.get(condition)
                row["target_suggest"] = round(percentile(values, min(percentiles)) - 1.0, 2)
                rows.append(row)
        elif profile == "product":
            dims = dimensions or ["power", "range", "adas", "cockpit", "price"]
            for dimension in dims:
                values = [
                    as_float(pick(record, "value", "score", default=0.0))
                    for record in compliant
                    if as_text(pick(record, "dimension", default="")) == dimension
                ]
                internal_values = [
                    as_float(pick(record, "value", "score", default=0.0))
                    for record in internal
                    if as_text(pick(record, "dimension", default="")) == dimension
                ]
                rows.append(
                    {
                        "dimension": dimension,
                        "competitors": len(values),
                        "benchmark_mean": round(mean(values), 3),
                        "benchmark_best": min(values) if values else None,
                        "internal": round(mean(internal_values), 3) if internal_values else None,
                        "confidence": round(min(1.0, len(values) / 3), 2),
                    }
                )
        else:
            accessible = [
                record
                for record in compliant
                if scope in {"project", "bu", "group"} or as_text(pick(record, "scope", default="project")) == scope
            ]
            hidden = len(compliant) - len(accessible)
            for record in accessible[:20]:
                rows.append(
                    {
                        "case": as_text(pick(record, "id", "title", default="")),
                        "scope": as_text(pick(record, "scope", default=scope)),
                        "benefit": as_float(pick(record, "benefit", "metric", default=0.0)),
                        "risk": as_text(pick(record, "risk", default="")),
                    }
                )
            rows.append({"case": "restricted_cases", "scope": "hidden", "benefit": None, "risk": f"count={hidden}"})
        fallback = {
            "summary": f"{len(rows)} benchmark rows for {profile}; {len(excluded)} sources excluded for licence",
            "recommendations": ["do not write targets into PLM; confirm with functional owners"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是竞争对标分析专家，非授权来源不纳入主结论。",
            user=to_json({"profile": profile, "rows": rows, "excluded": excluded}),
            fallback=fallback,
        )
        primary = to_csv(rows)
        secondary: Any
        if profile == "nvh":
            secondary = to_markdown(
                "NVH 目标值建议",
                {"摘要": note.get("summary", ""), "对标": rows, "合规排除": excluded},
            )
        elif profile == "product":
            secondary = {"options": rows, "narrative": note, "excluded": excluded}
        else:
            secondary = {"cases": rows, "narrative": note, "restricted_count": sum(1 for r in rows if r["scope"] == "hidden")}
        defaults = self.DEFAULTS.get(profile, (("benchmark.xlsx", "benchmark.json")))
        wanted = len(step.outputs) if getattr(step, "outputs", None) else len(defaults)
        payloads = [(defaults[0][0], primary), (defaults[1][0], secondary)]
        return payloads[:wanted], tokens


class CaePostprocess(DomainHandler):
    name = "cae_postprocess"
    us = ("US-321",)
    required = ("files",)
    description = "CAE 求解输出解析、基线对比；损坏即失败不出部分结论"

    async def run(self, inputs, ctx, step):
        files = as_records(inputs.get("files"))
        baseline = as_dict(inputs.get("baseline"))
        baseline_records = as_records(inputs.get("baseline"))
        fail_fast = bool(inputs.get("fail_fast", True))
        metrics = [as_text(m) for m in (inputs.get("metrics") or ["intrusion", "accel_peak", "energy_curve"])]
        rows = []
        corrupt = []
        for record in files:
            status = as_text(pick(record, "status", default="ok")).lower()
            if status in {"corrupt", "damaged", "truncated"}:
                corrupt.append(as_text(pick(record, "path", "file", default="unknown")))
                if fail_fast:
                    raise DomainInputError(
                        f"cae_postprocess: corrupt solver output(s): {', '.join(corrupt)}"
                    )
                continue
            values = as_dict(pick(record, "metrics", "values", default={}))
            per_file = baseline.get(as_text(pick(record, "path", default="")))
            for metric in metrics:
                value = as_float(values.get(metric, pick(record, metric, default=0.0)))
                base = as_float(per_file.get(metric)) if isinstance(per_file, dict) else as_float(
                    baseline.get(metric, 0.0)
                )
                rows.append(
                    {
                        "file": as_text(pick(record, "path", "file", default="")),
                        "metric": metric,
                        "value": value,
                        "baseline": base,
                        "delta": round(value - base, 4),
                        "delta_pct": round((value - base) / base * 100, 2) if base else None,
                    }
                )
        if not rows and baseline_records:
            rows = [
                {
                    "file": as_text(pick(record, "path", "file", default="")),
                    "metric": as_text(pick(record, "metric", default="")),
                    "value": as_float(pick(record, "value", default=0.0)),
                    "baseline": 0.0,
                    "delta": 0.0,
                    "delta_pct": None,
                }
                for record in baseline_records
            ]
        fallback = {
            "summary": f"{len(rows)} metric comparisons from {len(files)} result files",
            "recommendations": ["safety-relevant structures need CAE owner review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 CAE 后处理专家，指标必须可追溯到文件。",
            user=to_json(rows[:20]),
            fallback=fallback,
        )
        md = to_markdown(
            "CAE 仿真结果报告",
            {"摘要": note.get("summary", ""), "指标": rows, "损坏文件": corrupt or ["none"]},
        )
        return [("cae-report.pptx", md), ("metrics.json", {"metrics": rows, "narrative": note, "corrupt": corrupt})], tokens


class ModelQualityCheck(DomainHandler):
    name = "model_quality_check"
    us = ("US-322",)
    required = ("models",)
    description = "网格质量/材料缺失/边界异常检查并给出阻断建议"

    async def run(self, inputs, ctx, step):
        models = as_records(inputs.get("models"))
        material_lib = as_records(inputs.get("matlib"))
        categories = [as_text(c) for c in (inputs.get("categories") or ["mesh_quality", "material_missing", "boundary_anomaly"])]
        materials = {as_text(pick(item, "name", "material", default="")) for item in material_lib}
        rows = []
        for model in models:
            quality = as_float(pick(model, "mesh_quality", "quality", default=1.0))
            used = [as_text(m) for m in (pick(model, "materials", default=[]) or [])]
            missing = [name for name in used if materials and name not in materials]
            boundary = bool(pick(model, "boundary_anomaly", default=False))
            findings = []
            fatal = False
            if "mesh_quality" in categories and quality < 0.2:
                findings.append(f"mesh quality {quality:.2f} < 0.20")
                fatal = True
            elif "mesh_quality" in categories and quality < 0.4:
                findings.append(f"mesh quality warning {quality:.2f}")
            if "material_missing" in categories and missing:
                findings.append(f"missing materials: {', '.join(missing)}")
                fatal = True
            if "boundary_anomaly" in categories and boundary:
                findings.append("boundary condition anomaly")
                fatal = True
            rows.append(
                {
                    "model": as_text(pick(model, "id", "model_id", default="")),
                    "mesh_quality": quality,
                    "missing_materials": ";".join(missing),
                    "boundary_anomaly": boundary,
                    "findings": "; ".join(findings),
                    "block_submission": fatal,
                }
            )
        fallback = {
            "summary": f"{sum(1 for r in rows if r['block_submission'])} models blocked from solver submission",
            "recommendations": ["fix fatal mesh/material/boundary issues before solving"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 CAE 模型质量审核专家，阻断问题必须说明依据。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown(
            "CAE 模型质量检查",
            {"摘要": note.get("summary", ""), "模型": rows},
        )
        return [("model-check.md", md)], tokens


class PatentDisclosureDraft(DomainHandler):
    name = "patent_disclosure_draft"
    us = ("US-323",)
    required = ("scheme",)
    description = "技术交底书四段草稿与同族/现有技术相似度检索（域内）"

    async def run(self, inputs, ctx, step):
        scheme = inputs.get("scheme")
        patents = as_records(inputs.get("patents"))
        top_k = as_int(inputs.get("top_k") or 10, 10)
        sections = [as_text(s) for s in (inputs.get("sections") or ["技术问题", "技术方案", "实施例", "权利要求草案"])]
        scheme_text = to_json(scheme)
        ranked = []
        for patent in patents:
            text = " ".join(
                as_text(pick(patent, key, default=""))
                for key in ("title", "abstract", "claims", "description")
            )
            ranked.append(
                {
                    "patent": as_text(pick(patent, "id", "publication", default="")),
                    "title": as_text(pick(patent, "title", default="")),
                    "similarity": jaccard(scheme_text, text),
                    "family": as_text(pick(patent, "family", default="")),
                    "status": as_text(pick(patent, "status", default="active")),
                }
            )
        ranked.sort(key=lambda row: -row["similarity"])
        prior = ranked[:top_k]
        body = as_dict(scheme)
        content = {
            "技术问题": as_text(body.get("problem") or body.get("technical_problem") or "待补充技术问题"),
            "技术方案": as_text(body.get("solution") or body.get("technical_solution") or scheme_text),
            "实施例": as_text(body.get("embodiments") or body.get("example") or "待补充实施例"),
            "权利要求草案": "\n".join(
                f"{index + 1}. 一种{as_text(body.get('title', '技术方案'))}，其特征在于包括{feature}。"
                for index, feature in enumerate(body.get("features", []) or ["核心特征待补充"])
            ),
        }
        md_lines = ["# 技术交底书初稿", "", "> 绝密：仅域内检索，模型不记录 prompt/response。", ""]
        for section in sections:
            md_lines.extend([f"## {section}", content.get(section, "待补充"), ""])
        md_lines.append("## 现有技术")
        md_lines.append(to_markdown("", {"相似专利": prior}) if prior else "无域内命中。")
        fallback = {
            "summary": f"{len(prior)} prior-art candidates; top similarity {prior[0]['similarity'] if prior else 0}",
            "recommendations": ["patent attorney review required before filing"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是专利工程师，仅使用内部专利库，禁止外传技术方案。",
            user=to_json({"sections": sections, "prior": prior}),
            fallback=fallback,
        )
        md_lines.append(f"> {note.get('summary', '')}")
        return [("disclosure-draft.md", "\n".join(md_lines)), ("prior-art.xlsx", to_csv(prior))], tokens


class OaResponseDraft(DomainHandler):
    name = "oa_response_draft"
    us = ("US-324",)
    required = ("oa",)
    description = "审查意见逐条答复策略、权利要求修改前后对照（禁超范围）"

    async def run(self, inputs, ctx, step):
        oa = as_dict(inputs.get("oa"))
        points = as_records(oa.get("points") or inputs.get("oa"))
        application = as_dict(inputs.get("app"))
        claims = as_records(application.get("claims") or inputs.get("app"))
        comparison = as_records(inputs.get("comparison"))
        amend_scope = as_text(inputs.get("amend_scope", "no_broadening"))
        responses = []
        for point in points:
            text = as_text(pick(point, "text", "objection", "content", default=""))
            strategy = "argue"
            if "不清楚" in text or "支持" in text:
                strategy = "amend"
            elif "区别" in text or "对比" in text or comparison:
                strategy = "distinguish"
            responses.append(
                {
                    "point": as_text(pick(point, "id", "number", default="")),
                    "objection": text,
                    "strategy": strategy,
                    "evidence": ";".join(
                        as_text(pick(doc, "id", "title", default="")) for doc in comparison
                    ),
                }
            )
        amendments = []
        violations = []
        for claim in claims:
            before = as_text(pick(claim, "text", "claim", default=""))
            feature = as_text(pick(claim, "narrowing_feature", "feature", default=""))
            after = f"{before}，其特征在于{feature}" if feature else before
            broadening = bool(pick(claim, "broadens", default=False)) or (
                bool(after and before) and jaccard(after, before) < 0.5
            )
            if amend_scope == "no_broadening" and broadening:
                violations.append(as_text(pick(claim, "id", default="")))
            amendments.append(
                {
                    "claim": as_text(pick(claim, "id", "number", default="")),
                    "before": before,
                    "after": after,
                    "broadening_risk": broadening,
                }
            )
        fallback = {
            "summary": f"{len(responses)} OA points answered; {len(violations)} amendment scope risks",
            "recommendations": ["patent attorney confirmation required; no external letter generated"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是专利代理师，答复策略仅用于内部草稿，修改不得超范围。",
            user=to_json({"responses": responses, "amendments": amendments}),
            fallback=fallback,
        )
        md = to_markdown(
            "OA 答复要点",
            {"摘要": note.get("summary", ""), "逐条答复": responses, "修改范围风险": violations or ["none"]},
        )
        amend_md = to_markdown(
            "权利要求修改对照",
            {"修改": amendments},
        )
        return [("oa-response-draft.md", md), ("claim-amendments.md", amend_md)], tokens


class FtoAnalysis(DomainHandler):
    name = "fto_analysis"
    us = ("US-325",)
    required = ("features",)
    description = "技术特征↔权利要求 FTO 比对、法律状态过滤与风险分级"

    async def run(self, inputs, ctx, step):
        features = as_records(inputs.get("features"))
        patents = as_records(inputs.get("patents"))
        markets = [as_text(m) for m in (inputs.get("markets") or [])]
        legal = bool(inputs.get("legal", True))
        rows = []
        for feature in features:
            feature_text = as_text(pick(feature, "text", "description", "feature", default=""))
            for patent in patents:
                claim_text = " ".join(
                    as_text(pick(patent, key, default="")) for key in ("title", "claims", "abstract")
                )
                overlap = jaccard(feature_text, claim_text)
                status = as_text(pick(patent, "status", default="active")).lower()
                expired = status in {"expired", "invalid", "revoked"}
                patent_markets = {as_text(m) for m in (pick(patent, "markets", default=[]) or [])}
                market_match = not markets or not patent_markets or bool(set(markets) & patent_markets)
                score = overlap if market_match else overlap * 0.5
                if legal and expired:
                    score = min(score, 0.2)
                risk = risk_band(score, 0.6, 0.35)
                if legal and expired:
                    risk = "low"
                rows.append(
                    {
                        "feature": as_text(pick(feature, "id", default="")),
                        "patent": as_text(pick(patent, "id", "publication", default="")),
                        "overlap": overlap,
                        "status": status,
                        "risk": risk,
                        "market_match": market_match,
                        "note": "expired/invalid excluded from high risk" if legal and expired else "",
                    }
                )
        high = [row for row in rows if row["risk"] == "high"]
        fallback = {
            "summary": f"{len(high)} high-risk feature/patent pairs",
            "recommendations": ["patent attorney and legal review required; not for external response"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 FTO 专利分析专家，过期/失效专利不计高危。",
            user=to_json(high[:10]),
            fallback=fallback,
        )
        md = to_markdown(
            "FTO 风险备忘",
            {"摘要": note.get("summary", ""), "高风险": high or ["none"], "声明": "需专利律师与法务复核。"},
        )
        return [("fto-report.xlsx", to_csv(rows)), ("risk-memo.md", md)], tokens