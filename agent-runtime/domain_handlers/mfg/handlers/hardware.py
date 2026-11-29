"""Hardware / structure domain handlers (US-305..308, US-326)."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any

from domain_handlers.mfg.support import (
    DomainHandler,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_records,
    as_text,
    ctx_param,
    fan_out_values,
    narrative,
    pick,
    to_csv,
    to_json,
    to_markdown,
)

SEVERITY_WEIGHT = {"critical": 3.0, "high": 3.0, "major": 2.0, "medium": 2.0, "minor": 1.0, "low": 1.0}


class ComponentAlternateCheck(DomainHandler):
    name = "component_alternate_check"
    us = ("US-305",)
    required = ("bom", "candidates")
    description = "缺料替代器件多维度比对与三态分级（direct/verify/reject）"

    async def run(self, inputs, ctx, step):
        bom = as_records(inputs.get("bom"))
        candidates = as_records(inputs.get("candidates"))
        required_certs = [as_text(c) for c in (inputs.get("certs") or ["AEC-Q100", "AEC-Q101"])]
        dims = [as_text(d) for d in (inputs.get("dims") or ["electrical", "package", "temp_grade", "certification"])]
        shortage = {
            as_text(pick(item, "part", "part_number", "pn", default="")) for item in bom
        }
        requested = [as_text(item) for item in fan_out_values(inputs, ctx, "shortage_items")]
        if requested:
            shortage &= set(requested)
        if not shortage:
            shortage = {as_text(pick(c, "part", "for_part", default="")) for c in candidates}
        rows = []
        for candidate in candidates:
            for_part = as_text(pick(candidate, "part", "for_part", "replaces", default=""))
            if shortage and for_part not in shortage:
                continue
            certs = [as_text(c) for c in as_list(pick(candidate, "certifications", "certs", default=[]))]
            missing = [cert for cert in required_certs if cert not in certs]
            electrical_ok = bool(pick(candidate, "electrical_match", default=True))
            package_ok = bool(pick(candidate, "package_match", default=True))
            temp_ok = bool(pick(candidate, "temp_grade_match", default=True))
            lifecycle = as_text(pick(candidate, "lifecycle", default="active")).lower()
            checks = {
                "electrical": electrical_ok,
                "package": package_ok,
                "temp_grade": temp_ok,
                "certification": not missing,
                "lifecycle": lifecycle not in {"eol", "obsolete"},
            }
            active_checks = [checks.get(dim, True) for dim in dims]
            if missing or lifecycle in {"eol", "obsolete"}:
                grade = "reject"
            elif all(active_checks):
                grade = "direct"
            else:
                grade = "verify"
            bom_item = next(
                (item for item in bom if as_text(pick(item, "part", "part_number", default="")) == for_part),
                {},
            )
            safety = bool(pick(bom_item, "safety", "safety_related", default=False)) or "safety" in as_text(
                pick(bom_item, "category", default="")
            ).lower()
            rows.append(
                {
                    "part": for_part,
                    "candidate": as_text(pick(candidate, "candidate", "id", "mpn", default="")),
                    "grade": grade,
                    "missing_certs": ";".join(missing),
                    "dimensions": to_json({dim: checks.get(dim, True) for dim in dims}),
                    "lifecycle": lifecycle,
                    "safety_review": safety and grade != "direct",
                }
            )
        if not rows:
            rows = [
                {
                    "part": part,
                    "candidate": "",
                    "grade": "verify",
                    "missing_certs": ";".join(required_certs),
                    "dimensions": "{}",
                    "lifecycle": "",
                    "safety_review": True,
                }
                for part in sorted(shortage)
            ]
        counts = Counter(row["grade"] for row in rows)
        fallback = {
            "summary": f"{counts.get('direct', 0)} direct, {counts.get('verify', 0)} verify, {counts.get('reject', 0)} reject",
            "recommendations": ["safety circuits require FUSA/EMC review before BOM change"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是汽车电子硬件替代料评估专家，禁止自动修改 BOM。",
            user=to_json({"required_certs": required_certs, "counts": dict(counts)}),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("alternate-report.xlsx", to_csv(rows))], tokens


class DesignChecklistReview(DomainHandler):
    name = "design_checklist_review"
    us = ("US-306",)
    required = ("netlist",)
    description = "逐器件降额余量、热设计与 EMC 检查清单三态复核"

    async def run(self, inputs, ctx, step):
        netlist = as_records(inputs.get("netlist"))
        derating = as_dict(inputs.get("derating"))
        default_limit = as_float(derating.get("default", 0.8), 0.8)
        emc_raw = inputs.get("emc")
        if isinstance(emc_raw, dict) and isinstance(emc_raw.get("checks"), list):
            emc_records = as_records(emc_raw["checks"])
        else:
            emc_records = as_records(emc_raw)
        issues = []
        rows = []
        for record in netlist:
            ref = as_text(pick(record, "ref", "reference", "designator", default=""))
            stress = as_float(pick(record, "stress", "actual", default=0.0))
            rated = as_float(pick(record, "rated", "rating", default=0.0))
            category = as_text(pick(record, "category", default=""))
            limit = as_float(derating.get(ref, derating.get(category, default_limit)), default_limit)
            ratio = round(stress / rated, 3) if rated else 0.0
            violation = bool(rated) and ratio > limit
            safety = bool(pick(record, "safety", default=False)) or "safety" in category.lower()
            row = {
                "ref": ref,
                "category": category,
                "stress": stress,
                "rated": rated,
                "ratio": ratio,
                "limit": limit,
                "status": "fail" if violation else "pass",
                "safety_circuit": safety,
            }
            rows.append(row)
            if violation:
                issues.append(f"{ref}: derating {ratio:.2%} exceeds {limit:.0%}" + (" (safety)" if safety else ""))
        emc_rows = []
        for check in emc_records:
            status = as_text(pick(check, "status", default="unknown")).lower()
            if status not in {"pass", "fail", "n/a"}:
                status = "unknown"
            emc_rows.append(
                {
                    "check": as_text(pick(check, "id", "check", default="")),
                    "status": status,
                    "clause": as_text(pick(check, "clause", "reference", default="")),
                }
            )
            if status in {"fail", "unknown"}:
                issues.append(f"EMC {pick(check, 'id', default='check')}: {status}")
        checklist = {
            "derating": rows,
            "emc": emc_rows,
            "issues": issues,
            "counts": {
                "derating_fail": sum(1 for r in rows if r["status"] == "fail"),
                "emc_fail": sum(1 for r in emc_rows if r["status"] == "fail"),
                "emc_unknown": sum(1 for r in emc_rows if r["status"] == "unknown"),
            },
        }
        fallback = {
            "summary": f"{len(issues)} checklist findings require hardware owner sign-off",
            "recommendations": ["do not release schematic until derating and EMC issues close"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是汽车硬件原理图评审专家，输出位号、余量与规范条款。",
            user=to_json(checklist["counts"]),
            fallback=fallback,
        )
        md = to_markdown(
            "原理图降额与 EMC 复核",
            {
                "摘要": note.get("summary", ""),
                "问题": issues or ["none"],
                "降额检查": rows,
                "EMC 检查": emc_rows,
            },
        )
        return [("design-review.md", md), ("checklist.json", checklist)], tokens


class EcnImpactAnalysis(DomainHandler):
    name = "ecn_impact_analysis"
    us = ("US-307", "US-326")
    required = ("ecn",)
    description = "ECN→零件→父级→工装→工厂影响面；区分文档/实物变更"

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "bom"))
        ecns = as_records(inputs.get("ecn"))
        drawings = as_records(inputs.get("drawings"))
        if mode == "manual":
            return await self._manual(inputs, ctx, step, ecns, drawings)
        bom = as_records(inputs.get("bom"))
        by_part: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for item in bom:
            by_part[as_text(pick(item, "part", "part_number", default=""))].append(item)

        def walk_parents(part: str, seen: set[str]) -> list[str]:
            chain = []
            for parent in {as_text(pick(item, "parent", "parent_part", default="")) for item in by_part.get(part, [])}:
                if parent and parent not in seen:
                    seen.add(parent)
                    chain.append(parent)
                    chain.extend(walk_parents(parent, seen))
            return chain

        rows = []
        for ecn in ecns:
            part = as_text(pick(ecn, "part", "part_number", default=""))
            change_type = as_text(pick(ecn, "type", "change_type", default="physical")).lower()
            doc_change = change_type in {"document", "doc", "drawing"} or not by_part.get(part)
            parents = walk_parents(part, {part})
            related = by_part.get(part, [])
            tooling = sorted({as_text(pick(item, "tooling", default="")) for item in related} - {""})
            factories = sorted({as_text(pick(item, "factory", default="")) for item in related} - {""})
            models = sorted({as_text(pick(item, "model", default="")) for item in related} - {""})
            affected_drawings = [
                as_text(pick(d, "id", "drawing", default=""))
                for d in drawings
                if part and part in as_text(d)
            ]
            rows.append(
                {
                    "ecn": as_text(pick(ecn, "id", "ecn_id", default="")),
                    "part": part,
                    "change_type": "document" if doc_change else "physical",
                    "parents": ";".join(parents),
                    "tooling": ";".join(tooling),
                    "factories": ";".join(factories),
                    "models": ";".join(models),
                    "drawings": ";".join(affected_drawings),
                }
            )
        fallback = {
            "summary": f"{len(rows)} ECN impacted parts across {len({m for r in rows for m in r['models'].split(';') if m})} models",
            "recommendations": ["confirm document-only changes do not require physical rework"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 PLM ECN 影响分析专家，跨车型列示但不得合并权限。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("ecn-impact.xlsx", to_csv(rows))], tokens

    async def _manual(self, inputs, ctx, step, ecns, drawings):
        manual = as_records(inputs.get("manual"))
        affected: list[dict[str, Any]] = []
        diff_lines = ["# 维修手册同步差异", ""]
        for ecn in ecns:
            ecn_id = as_text(pick(ecn, "id", "ecn_id", default=""))
            part = as_text(pick(ecn, "part", "part_number", default=""))
            section_hint = as_text(pick(ecn, "section", default=""))
            matches = [
                section
                for section in manual
                if (section_hint and section_hint in as_text(section))
                or (part and part in as_text(section))
                or part in {as_text(pick(d, "part", default="")) for d in drawings}
            ]
            if not matches and manual:
                matches = manual[:1]
            for section in matches:
                affected.append(
                    {
                        "ecn": ecn_id,
                        "section": as_text(pick(section, "section", "id", default="")),
                        "title": as_text(pick(section, "title", default="")),
                        "change": as_text(pick(ecn, "description", "title", default="")),
                        "safety_warning": "warning" in as_text(section).lower()
                        or bool(pick(section, "safety_warning", default=False)),
                    }
                )
                diff_lines.append(
                    f"## {affected[-1]['section']} {affected[-1]['title']}\n- ECN {ecn_id}: {affected[-1]['change']}\n"
                )
        fallback = {
            "summary": f"{len(affected)} manual sections require revision",
            "recommendations": ["safety warning sections need human confirmation"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是售后维修手册工程师，安全警告章节必须人工确认。",
            user=to_json(affected),
            fallback=fallback,
        )
        diff_lines.append(f"> {note.get('summary', '')}")
        return [
            ("manual-diff.md", "\n".join(diff_lines) + "\n"),
            ("affected-sections.json", {"affected": affected, "narrative": note}),
        ], tokens


class DmuInterferenceSummary(DomainHandler):
    name = "dmu_interference_summary"
    us = ("US-308",)
    required = ("dmu",)
    description = "DMU 干涉按严重度/总成聚合 Top N 与排查顺序"

    async def run(self, inputs, ctx, step):
        records = as_records(inputs.get("dmu"))
        top_n = as_int(inputs.get("top_n") or ctx_param(ctx, "top_n", 20), 20)
        ranked = []
        for record in records:
            severity = as_text(pick(record, "severity", "level", default="minor")).lower()
            interference = as_float(pick(record, "interference", "depth", "value", default=0.0))
            score = round(SEVERITY_WEIGHT.get(severity, 1.0) * (interference or 1.0), 4)
            ranked.append(
                {
                    "assembly": as_text(pick(record, "assembly", "assembly_id", default="")),
                    "component": as_text(pick(record, "component", "part", default="")),
                    "severity": severity,
                    "interference": interference,
                    "score": score,
                }
            )
        ranked.sort(key=lambda row: (-row["score"], row["assembly"], row["component"]))
        top = ranked[:top_n]
        by_assembly = Counter(row["assembly"] for row in top)
        fallback = {
            "summary": f"{len(ranked)} interferences, top {len(top)} ranked for review",
            "recommendations": ["inspect highest-score assemblies first; CAD execution is out of scope"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是整车 DMU 干涉分析专家，仅汇总报告，不运行 CAD。",
            user=to_json(top[:10]),
            fallback=fallback,
        )
        md = to_markdown(
            "DMU 干涉汇总",
            {
                "摘要": note.get("summary", ""),
                "排查顺序": top,
                "按总成": [{"assembly": key, "count": value} for key, value in by_assembly.most_common()],
            },
        )
        return [("interference-summary.md", md)], tokens