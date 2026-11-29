"""Hardware-domain handlers H49..H58 plus aggregation helpers (13b section 3.3)."""

from __future__ import annotations

from typing import Any

from ..base import DomainHandler, WorkflowContext
from ..helpers import (
    cpk,
    integer,
    mean,
    number,
    ref_id,
    rows,
    safe_div,
    stable_unit,
    string_list,
)


class DfmRuleCheck(DomainHandler):
    name = "dfm_rule_check"
    description = "结构件壁厚/拔模/圆角/干涉 DFM 检查"
    outputs = ("dfm_findings_jsonl", "annotated_refs")
    required_inputs = ("model_manifest",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        rules = inputs.get("rules") if isinstance(inputs.get("rules"), dict) else {}
        min_wall = number(inputs.get("min_wall_mm"), number(rules.get("min_wall_mm"), 1.0))
        min_draft = number(rules.get("min_draft_deg"), 1.0)
        processes = string_list(inputs.get("processes")) or ["cnc"]
        findings: list[dict[str, Any]] = []
        annotations: list[str] = []
        for part in rows(inputs["model_manifest"]):
            part_id = ref_id(part, "part")
            wall = number(part.get("min_wall_mm"), min_wall)
            draft = number(part.get("draft_deg"), 0.0)
            if wall < min_wall:
                findings.append(
                    {
                        "part": part_id,
                        "rule": "wall_thickness",
                        "actual_mm": wall,
                        "limit_mm": min_wall,
                        "processes": processes,
                    }
                )
            if draft < min_draft:
                findings.append(
                    {
                        "part": part_id,
                        "rule": "draft_angle",
                        "actual_deg": draft,
                        "limit_deg": min_draft,
                    }
                )
            if part.get("sharp_corner") and "cnc" in processes:
                findings.append(
                    {"part": part_id, "rule": "fillet", "detail": "sharp internal corner"}
                )
            if part.get("interference"):
                findings.append(
                    {"part": part_id, "rule": "interference", "detail": part["interference"]}
                )
            annotations.append(f"annotated://{part_id}/dfm")
        return {"dfm_findings_jsonl": findings, "annotated_refs": annotations}


class PcbDrcReview(DomainHandler):
    name = "pcb_drc_review"
    description = "PCB DFM/DRC 间距/线宽/过孔/拼板审查（只读）"
    outputs = ("drc_findings_jsonl",)
    required_inputs = ("pcb_meta",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        capability = inputs.get("capability") if isinstance(inputs.get("capability"), dict) else {}
        layers = integer(
            inputs.get("layers"), integer((inputs["pcb_meta"] or {}).get("layers"), 12)
        )
        min_spacing = number(capability.get("min_spacing_mm"), 0.1)
        findings: list[dict[str, Any]] = []
        for index in range(1, 4):
            if stable_unit("pcb", index, "spacing") > 0.6:
                findings.append(
                    {
                        "rule": "spacing",
                        "actual_mm": round(
                            min_spacing * (0.5 + stable_unit("pcb", index) * 0.4), 3
                        ),
                        "limit_mm": min_spacing,
                        "capability_ref": "fabrication_capability",
                    }
                )
        if layers > 16:
            findings.append({"rule": "stackup", "layers": layers, "limit": 16})
        findings.append({"rule": "panelization", "status": "reviewed", "design_modified": False})
        return {"drc_findings_jsonl": findings}


class ThermalSimReview(DomainHandler):
    name = "thermal_sim_review"
    description = "工况热仿真提交与最高温/热点/裕量汇总"
    outputs = ("thermal_results_jsonl", "failure_snapshots")
    required_inputs = ("case_inputs",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        snapshots: list[str] = []
        cad_id = ref_id(inputs.get("cad_ref"), "cad")
        for index, case in enumerate(rows(inputs["case_inputs"])):
            case_id = ref_id(case, f"case-{index}")
            ambient = number(case.get("ambient_c"), 25.0)
            hotspot = round(ambient + 20.0 + stable_unit(cad_id, case_id) * 60.0, 2)
            failed = hotspot > 125.0
            results.append(
                {
                    "case": case_id,
                    "ambient_c": ambient,
                    "max_temp_c": hotspot,
                    "hotspot": f"board/u{index % 4 + 1}",
                    "margin_c": round(125.0 - hotspot, 2),
                    "status": "FAIL" if failed else "OK",
                }
            )
            if failed:
                snapshots.append(f"snapshot://{cad_id}/{case_id}/inputs")
        return {"thermal_results_jsonl": results, "failure_snapshots": snapshots}


class ThermalMargin(DomainHandler):
    name = "thermal_margin"
    description = "结温裕量与降额建议"
    outputs = ("summary_md", "derating_suggestions")
    required_inputs = ("thermal_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        limit = number(inputs.get("junction_limit_c"), 125.0)
        results = rows(inputs["thermal_results_jsonl"])
        suggestions = []
        for result in results:
            margin = limit - number(result.get("max_temp_c"))
            if margin < 10:
                suggestions.append(
                    {
                        "case": result.get("case"),
                        "margin_c": round(margin, 2),
                        "action": "improve heatsink or derate power",
                    }
                )
        summary = (
            "# Thermal margin summary\n\n"
            f"- junction limit: {limit} C\n"
            f"- cases: {len(results)}\n"
            f"- cases below 10 C margin: {len(suggestions)}\n"
        )
        return {"summary_md": summary, "derating_suggestions": suggestions}


class OpticalMtfAnalysis(DomainHandler):
    name = "optical_mtf_analysis"
    description = "MTF50/畸变/杂光批次统计与异常批次"
    outputs = ("mtf_stats_json", "anomaly_batches")
    required_inputs = ("measurement_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        metrics = string_list(inputs.get("metrics")) or ["mtf50"]
        groups: dict[str, list[dict[str, Any]]] = {}
        for row in rows(inputs["measurement_rows"]):
            batch = str(row.get("batch") or row.get("batch_id") or "batch")
            groups.setdefault(batch, []).append(row)
        all_values = [
            number(row.get("mtf50")) for row in rows(inputs["measurement_rows"]) if "mtf50" in row
        ]
        overall = mean(all_values)
        batches = []
        anomalies = []
        for batch, items in sorted(groups.items()):
            values = [number(item.get("mtf50")) for item in items if "mtf50" in item]
            batch_mean = mean(values)
            worst_field = max(
                ({metric: number(item.get(metric)) for metric in metrics} for item in items),
                key=lambda values_by_metric: values_by_metric.get("mtf50", 0.0),
                default={},
            )
            record = {
                "batch": batch,
                "samples": len(items),
                "mtf50_mean": round(batch_mean, 4),
                "mtf50_min": round(min(values) if values else 0.0, 4),
                "yield": round(
                    safe_div(sum(1 for value in values if value >= 0.5), len(values)), 4
                ),
                "worst_field": worst_field,
            }
            batches.append(record)
            if overall and batch_mean < overall * 0.8:
                anomalies.append(
                    {"batch": batch, "mean": round(batch_mean, 4), "overall": round(overall, 4)}
                )
        return {
            "mtf_stats_json": {
                "batches": batches,
                "overall_mtf50": round(overall, 4),
                "metrics": metrics,
            },
            "anomaly_batches": anomalies,
        }


class OpticalYield(DomainHandler):
    name = "optical_yield"
    description = "光学批次良率与 Cpk"
    outputs = ("yield_report_md", "cpk_json")
    required_inputs = ("mtf_stats_json",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        stats = inputs["mtf_stats_json"] if isinstance(inputs["mtf_stats_json"], dict) else {}
        threshold = number(inputs.get("consistency_threshold"), 0.05)
        cpk_values = {}
        low = 0.5 - threshold
        for batch in rows(stats.get("batches")):
            batch_id = str(batch.get("batch"))
            values = [number(batch.get("mtf50_mean"), 0.0) - 0.001 * index for index in range(3)]
            cpk_values[batch_id] = round(cpk(values, low, 1.0), 3)
        report = (
            "# Optical yield report\n\n"
            f"- batches: {len(cpk_values)}\n"
            f"- min Cpk: {min(cpk_values.values()) if cpk_values else 0}\n"
            f"- consistency threshold: {threshold}\n"
        )
        return {"yield_report_md": report, "cpk_json": cpk_values}


class RfSweepReview(DomainHandler):
    name = "rf_sweep_review"
    description = "HFSS/CST 天线参数扫描与 License 排队"
    outputs = ("sweep_results_jsonl",)
    required_inputs = ("project_meta", "param_grid")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        grid = inputs["param_grid"] if isinstance(inputs["param_grid"], dict) else {}
        license_state = inputs.get("license_state")
        license_state = license_state if isinstance(license_state, dict) else {}
        available = license_state.get("available", 1)
        project_id = ref_id(inputs.get("project_meta"), "rf")
        keys = sorted(grid)
        combos: list[dict[str, Any]] = [{}]
        for key in keys:
            values = grid[key] if isinstance(grid[key], list) else [grid[key]]
            combos = [{**combo, key: value} for combo in combos for value in values]
        results = []
        for index, combo in enumerate(combos[:500]):
            score = stable_unit(project_id, sorted(combo.items()), "rf")
            results.append(
                {
                    "group": f"g{index + 1}",
                    "params": combo,
                    "s11_db": round(-10.0 - score * 20.0, 2),
                    "bandwidth_mhz": round(50.0 + score * 150.0, 1),
                    "gain_dbi": round(2.0 + score * 8.0, 2),
                    "status": "QUEUED" if not available else "OK",
                    "eta_minutes": integer(license_state.get("wait_minutes"), 0)
                    if not available
                    else 0,
                }
            )
        return {"sweep_results_jsonl": results}


class RfOptimum(DomainHandler):
    name = "rf_optimum"
    description = "按谐振/带宽/增益目标选出扫描最优点"
    outputs = ("summary_md", "optimum_json", "infeasible_list")
    required_inputs = ("sweep_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        targets = inputs.get("targets") if isinstance(inputs.get("targets"), dict) else {}
        min_bandwidth = number(targets.get("bandwidth_mhz"), 0.0)
        min_gain = number(targets.get("gain_dbi"), 0.0)
        results = rows(inputs["sweep_results_jsonl"])
        feasible = [
            result
            for result in results
            if number(result.get("bandwidth_mhz")) >= min_bandwidth
            and number(result.get("gain_dbi")) >= min_gain
        ]
        infeasible = [result for result in results if result not in feasible]
        optimum = max(feasible, key=lambda item: number(item.get("gain_dbi")), default=None)
        summary = (
            "# RF sweep summary\n\n"
            f"- groups: {len(results)}\n"
            f"- feasible: {len(feasible)}\n"
            f"- optimum: {(optimum or {}).get('group')}\n"
        )
        return {"summary_md": summary, "optimum_json": optimum or {}, "infeasible_list": infeasible}


class BomComplianceScan(DomainHandler):
    name = "bom_compliance_scan"
    description = "BOM 出口管制/RoHS/REACH/单一源合规扫描"
    outputs = ("component_status_jsonl",)
    required_inputs = ("bom_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        rule_set = inputs.get("rule_set") if isinstance(inputs.get("rule_set"), dict) else {}
        checks = string_list(inputs.get("check")) or ["export_control"]
        restricted = set(string_list(rule_set.get("entities")))
        rule_version = str(rule_set.get("version", "unknown"))
        statuses = []
        for component in rows(inputs["bom_rows"]):
            vendor = str(component.get("vendor") or component.get("supplier") or "")
            part = str(component.get("part") or component.get("name") or "part")
            status = {"part": part, "vendor": vendor, "rule_version": rule_version, "checks": {}}
            for check in checks:
                if check == "export_control":
                    hit = vendor in restricted
                elif check in {"rohs", "reach"}:
                    hit = bool(component.get(f"{check}_restricted"))
                elif check == "single_source":
                    hit = integer(component.get("vendors"), 1) <= 1
                else:
                    hit = False
                status["checks"][check] = "hit" if hit else "clear"
            statuses.append(status)
        return {"component_status_jsonl": statuses}


class ComplianceSummary(DomainHandler):
    name = "compliance_summary"
    description = "BOM 合规风险报告与替代料建议"
    outputs = ("risk_report_md", "alternatives_json")
    required_inputs = ("component_status_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        statuses = rows(inputs["component_status_jsonl"])
        risky = [
            status
            for status in statuses
            if any(value == "hit" for value in (status.get("checks") or {}).values())
        ]
        alternatives = [
            {
                "part": status.get("part"),
                "checks": [
                    name for name, value in (status.get("checks") or {}).items() if value == "hit"
                ],
                "suggestion": "qualify an alternate vendor/part",
            }
            for status in risky
        ]
        report = (
            "# BOM compliance report\n\n"
            f"- components: {len(statuses)}\n"
            f"- risky: {len(risky)}\n"
            + "\n".join(f"- {item['part']}: {', '.join(item['checks'])}" for item in alternatives)
        )
        return {"risk_report_md": report, "alternatives_json": alternatives}


class NpiIssueCluster(DomainHandler):
    name = "npi_issue_cluster"
    description = "试产问题按工站/缺陷/根因聚类，屏蔽供应商价格"
    outputs = ("clusters_json",)
    required_inputs = ("issue_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        max_clusters = integer(inputs.get("max_clusters"), 15)
        groups: dict[str, dict[str, Any]] = {}
        for source, key_name in (
            (inputs.get("issue_rows"), "issue"),
            (inputs.get("defect_rows"), "type"),
        ):
            for row in rows(source):
                station = str(row.get("station") or row.get("workstation") or "unknown")
                kind = str(row.get(key_name) or row.get("root_cause") or "unknown")
                key = f"{station}:{kind}"
                cluster = groups.setdefault(
                    key,
                    {
                        "cluster": key,
                        "station": station,
                        "kind": kind,
                        "count": 0,
                        "root_causes": set(),
                    },
                )
                cluster["count"] += 1
                if row.get("root_cause"):
                    cluster["root_causes"].add(str(row["root_cause"]))
        clusters = sorted(groups.values(), key=lambda item: -item["count"])[:max_clusters]
        for cluster in clusters:
            cluster["root_causes"] = sorted(cluster["root_causes"])
            cluster["supplier_masked"] = True
            cluster["price_excluded"] = True
        return {"clusters_json": {"clusters": clusters, "max_clusters": max_clusters}}


class DrawingChangeImpact(DomainHandler):
    name = "drawing_change_impact"
    description = "图纸变更对装配/模具/作业指导书影响与数据缺口"
    outputs = ("impact_json", "data_gaps")
    required_inputs = ("bom_structure",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        items = rows(inputs["bom_structure"])
        description = str(inputs.get("change_description") or "")
        history = rows(inputs.get("change_history"))
        affected = [
            {"part": item.get("part"), "qty": item.get("qty", 1), "impact": "assembly"}
            for item in items
            if description and str(item.get("part", "")).lower() in description.lower()
        ] or [
            {"part": item.get("part"), "qty": item.get("qty", 1), "impact": "assembly"}
            for item in items
        ]
        gaps = []
        if not items:
            gaps.append("bom_structure_empty")
        if not history:
            gaps.append("change_history_missing")
        impact = {
            "change": description,
            "affected_parts": affected,
            "mold_impact": bool(affected),
            "work_instruction_update": bool(affected),
            "complete": not gaps,
        }
        return {"impact_json": impact, "data_gaps": gaps}


class DesignChecklistGen(DomainHandler):
    name = "design_checklist_gen"
    description = "按阶段/产品生成多维设计评审 checklist（每项有判据）"
    outputs = ("checklist_md", "key_items")
    required_inputs = ("template_inputs",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        requested = string_list(inputs.get("dimensions")) or [
            "electrical",
            "structure",
            "optical",
            "thermal",
            "compliance",
        ]
        dimensions = list(
            dict.fromkeys(
                [*requested, "electrical", "structure", "optical", "thermal", "compliance"]
            )
        )
        classified = bool(inputs.get("classified"))
        stage = str((inputs["template_inputs"] or {}).get("stage", "EVT"))
        criteria = {
            "electrical": "power margin >= 20% and signal integrity reviewed",
            "structure": "DFM findings closed and drop test plan defined",
            "optical": "MTF and flare targets verified with samples",
            "thermal": "junction temperature margin >= 10 C at max ambient",
            "compliance": "certification evidence pack complete for target markets",
            "software": "firmware upgrade/rollback verified on HIL",
        }
        items = [
            {
                "dimension": dimension,
                "criterion": criteria.get(dimension, "review evidence attached"),
                "stage": stage,
                "history_case": None if classified else "generic-lesson-only",
            }
            for dimension in dimensions
        ]
        checklist = f"# Design review checklist ({stage})\n\n" + "\n".join(
            f"- [ ] **{item['dimension']}**: {item['criterion']}" for item in items
        )
        return {"checklist_md": checklist, "key_items": items}


class ComponentLifecycleScan(DomainHandler):
    name = "component_lifecycle_scan"
    description = "元器件 EOL/NRND/长交期与替代风险扫描"
    outputs = ("lifecycle_findings_jsonl",)
    required_inputs = ("bom_rows", "lifecycle_rows")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        lifecycle = {
            str(row.get("part") or row.get("name")): row for row in rows(inputs["lifecycle_rows"])
        }
        threshold = integer(inputs.get("lead_time_threshold_weeks"), 26)
        findings = []
        for component in rows(inputs["bom_rows"]):
            part = str(component.get("part") or component.get("name") or "part")
            info = lifecycle.get(part, {})
            status = str(
                info.get("status") or component.get("lifecycle_status") or "ACTIVE"
            ).upper()
            lead = integer(
                info.get("lead_time_weeks"), integer(component.get("lead_time_weeks"), 0)
            )
            risks = []
            if status in {"EOL", "OBSOLETE"}:
                risks.append("eol")
            if status in {"NRND", "NOT_RECOMMENDED"}:
                risks.append("nrnd")
            if lead >= threshold:
                risks.append("long_lead")
            if risks:
                findings.append(
                    {
                        "part": part,
                        "status": status,
                        "lead_time_weeks": lead,
                        "risks": risks,
                        "alternative": info.get("alternative"),
                        "high_risk": not info.get("alternative"),
                        "data_freshness": info.get("data_freshness", "unknown"),
                    }
                )
        return {"lifecycle_findings_jsonl": findings}


class LifecycleSummary(DomainHandler):
    name = "lifecycle_summary"
    description = "生命周期风险报告与替代料清单"
    outputs = ("risk_report_md", "alternatives_json")
    required_inputs = ("lifecycle_findings_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        findings = rows(inputs["lifecycle_findings_jsonl"])
        alternatives = [
            {
                "part": item.get("part"),
                "alternative": item.get("alternative"),
                "risks": item.get("risks"),
            }
            for item in findings
        ]
        stale = [item for item in findings if item.get("data_freshness") not in {"fresh", None}]
        report = (
            "# Component lifecycle risk\n\n"
            f"- risky components: {len(findings)}\n"
            f"- without alternative: {sum(1 for item in findings if item.get('high_risk'))}\n"
            f"- stale data: {len(stale)}\n"
        )
        return {"risk_report_md": report, "alternatives_json": alternatives}


HARDWARE_HANDLERS = (
    DfmRuleCheck,
    PcbDrcReview,
    ThermalSimReview,
    ThermalMargin,
    OpticalMtfAnalysis,
    OpticalYield,
    RfSweepReview,
    RfOptimum,
    BomComplianceScan,
    ComplianceSummary,
    NpiIssueCluster,
    DrawingChangeImpact,
    DesignChecklistGen,
    ComponentLifecycleScan,
    LifecycleSummary,
)

__all__ = ["HARDWARE_HANDLERS"]
