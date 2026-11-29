"""Quality, equipment and EHS domain handlers (US-337..343)."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date
from typing import Any

from domain_handlers.mfg.support import (
    DomainHandler,
    as_dict,
    as_float,
    as_int,
    as_records,
    as_text,
    ctx_param,
    jaccard,
    mean,
    narrative,
    pick,
    to_csv,
    to_json,
    to_markdown,
)

PPAP_ELEMENTS = (
    "design_records",
    "engineering_change_documents",
    "dfmea",
    "process_flow_diagram",
    "pfmea",
    "control_plan",
    "msa",
    "dimensional_results",
    "material_performance_test",
    "initial_process_study",
    "qualified_laboratory",
    "appearance_approval",
    "sample_parts",
    "master_sample",
    "checking_aids",
    "customer_specific_requirements",
    "psw",
    "packaging",
)

PPAP_ALIASES = {
    "design_records": ("design record", "设计记录"),
    "engineering_change_documents": ("change document", "变更"),
    "dfmea": ("dfmea",),
    "process_flow_diagram": ("process flow", "流程图"),
    "pfmea": ("pfmea",),
    "control_plan": ("control plan", "控制计划"),
    "msa": ("msa", "测量系统"),
    "dimensional_results": ("dimensional", "尺寸"),
    "material_performance_test": ("material", "性能"),
    "initial_process_study": ("initial process", "初始过程"),
    "qualified_laboratory": ("laboratory", "实验室"),
    "appearance_approval": ("appearance", "外观"),
    "sample_parts": ("sample part", "样件"),
    "master_sample": ("master sample", "封样"),
    "checking_aids": ("checking aid", "检具"),
    "customer_specific_requirements": ("customer specific", "客户特殊"),
    "psw": ("psw", "零件提交保证"),
    "packaging": ("packaging", "包装"),
}


class PpapCheck(DomainHandler):
    name = "ppap_check"
    us = ("US-337",)
    required = ("pack",)
    description = "18 类 PPAP 文件齐全/缺失/过期/未签署四态与 PFMEA/CP 版本阻断"

    async def run(self, inputs, ctx, step):
        pack = as_records(inputs.get("pack"))
        requirements = as_records(inputs.get("requirements"))
        level = as_int(inputs.get("level") or 3, 3)
        present: dict[str, dict[str, Any]] = {}
        for record in pack:
            name = as_text(pick(record, "doc", "name", "document", default="")).lower()
            for element, aliases in PPAP_ALIASES.items():
                if any(alias in name for alias in aliases):
                    present[element] = record
                    break
        rows = []
        for element in PPAP_ELEMENTS:
            record = present.get(element)
            expiry = as_text(pick(record or {}, "expiry", default=""))
            if record is None:
                state = "missing"
            elif bool(pick(record, "expired", default=False)) or (expiry and expiry < "2025-01-01"):
                state = "expired"
            elif not bool(pick(record, "signed", default=False)):
                state = "unsigned"
            else:
                state = "present"
            rows.append(
                {
                    "element": element,
                    "state": state,
                    "version": as_text(pick(record or {}, "version", default="")),
                    "signed": bool(pick(record or {}, "signed", default=False)),
                }
            )
        pfmea_version = next((r["version"] for r in rows if r["element"] == "pfmea"), "")
        cp_version = next((r["version"] for r in rows if r["element"] == "control_plan"), "")
        version_mismatch = bool(pfmea_version and cp_version and pfmea_version != cp_version)
        blocked = version_mismatch or any(r["state"] == "missing" for r in rows)
        counts = Counter(r["state"] for r in rows)
        signoff = {
            "submission_level": level,
            "requirements": len(requirements),
            "counts": dict(counts),
            "version_mismatch": version_mismatch,
            "blocked": blocked,
            "ready_for_customer": not blocked and counts.get("unsigned", 0) == 0,
        }
        fallback = {
            "summary": f"PPAP {counts.get('present', 0)}/{len(PPAP_ELEMENTS)} present; blocked={blocked}",
            "recommendations": ["quality manager sign-off required before customer submission"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 PPAP 质量工程师，PFMEA/CP 版本不一致必须阻断。",
            user=to_json(signoff),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("ppap-gaps.xlsx", to_csv(rows)), ("signoff-status.json", signoff)], tokens


class EightDDraft(DomainHandler):
    name = "eight_d_draft"
    us = ("US-338",)
    required = ("complaint",)
    description = "8D D1–D4 草稿、围堵候选、相似 8D 复用（不判责）"

    async def run(self, inputs, ctx, step):
        complaint = as_dict(inputs.get("complaint"))
        trace = as_records(inputs.get("trace"))
        history = as_records(inputs.get("history"))
        stage_limit = as_int(inputs.get("stage_limit") or 4, 4)
        description = as_text(complaint.get("description", complaint))
        owner = as_text(complaint.get("owner", "quality_engineer"))
        team = [owner, "process_engineer", "supplier_quality_engineer"][: min(3, stage_limit + 1)]
        containment = [
            {"action": "sort_and_quarantine_inventory", "evidence": [as_text(t) for t in trace[:3]]},
            {"action": "notify_customer_service", "evidence": [as_text(complaint.get("id", ""))]},
            {"action": "supplier_lot_screening", "evidence": [as_text(t) for t in trace if "supplier" in as_text(t)]},
        ]
        similar = []
        for record in history:
            similarity = jaccard(description, record)
            similar.append(
                {
                    "case": as_text(pick(record, "id", default="")),
                    "root_cause": as_text(pick(record, "root_cause", default="")),
                    "actions": as_text(pick(record, "actions", default="")),
                    "effectiveness": as_float(pick(record, "effectiveness", default=0.0)),
                    "similarity": similarity,
                }
            )
        similar.sort(key=lambda row: -row["similarity"])
        stages = {
            "D1": {"team": team},
            "D2": {"problem": description, "trace_records": len(trace)},
            "D3": {"containment_candidates": containment},
            "D4": {"root_cause_candidates": [case["root_cause"] for case in similar if case["root_cause"]][:3]},
        }
        limited = {key: value for key, value in stages.items() if int(key[1]) <= stage_limit}
        md = to_markdown(
            "8D 报告草稿",
            {
                "阶段": limited,
                "相似案例": similar[:5],
                "声明": "根因涉供应商标 SQE 联合评审，不判定责任。",
            },
        )
        fallback = {
            "summary": f"D1-D{min(stage_limit, 4)} drafted with {len(similar)} similar cases",
            "recommendations": ["supplier-related root causes require SQE joint review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 8D 质量工程师，D1-D4 附证据链接，不判责。",
            user=to_json(limited),
            fallback=fallback,
        )
        return [
            ("8d-draft.md", md + f"\n> {note.get('summary', '')}\n"),
            ("similar-cases.xlsx", to_csv(similar[:10])),
        ], tokens


class EquipmentOeeAnalysis(DomainHandler):
    name = "equipment_oee_analysis"
    us = ("US-340",)
    required = ("wo",)
    description = "设备故障 Top20、MTBF/MTTR、六大损失与维修优先级"

    async def run(self, inputs, ctx, step):
        workorders = as_records(inputs.get("wo"))
        downtime = as_records(inputs.get("downtime"))
        iot = as_records(inputs.get("iot"))
        loss_model = as_text(inputs.get("loss_model", "six_loss"))
        faults = Counter(
            (as_text(pick(item, "asset", "device", default="")), as_text(pick(item, "fault", "cause", default="")))
            for item in workorders
        )
        downtime_by_asset: dict[str, float] = defaultdict(float)
        for record in downtime:
            downtime_by_asset[as_text(pick(record, "asset", "device", default=""))] += as_float(
                pick(record, "minutes", "downtime_min", default=0.0)
            )
        operating_hours = sum(
            as_float(pick(record, "operating_hours", "hours", default=24 * 30)) for record in iot
        ) or 24 * 30
        failures = max(1, len(workorders))
        mttr = round(sum(downtime_by_asset.values()) / failures, 2)
        mtbf = round(operating_hours * 60 / failures, 2)
        loss_rows = []
        for (asset, fault), count in faults.most_common(20):
            minutes = downtime_by_asset.get(asset, 0.0)
            loss_rows.append(
                {
                    "asset": asset,
                    "fault": fault,
                    "occurrences": count,
                    "downtime_minutes": round(minutes, 2),
                    "mtbf_minutes": mtbf,
                    "mttr_minutes": mttr,
                    "repeat_failure": count > 1,
                    "recommendation": "root_cause_investigation" if count > 1 else "monitor",
                }
            )
        loss_categories = {
            "availability": round(sum(downtime_by_asset.values()), 2),
            "performance": round(sum(as_float(pick(r, "performance_loss_min", default=0.0)) for r in workorders), 2),
            "quality": round(sum(as_float(pick(r, "quality_loss_min", default=0.0)) for r in workorders), 2),
            "setup": round(sum(as_float(pick(r, "setup_min", default=0.0)) for r in workorders), 2),
            "minor_stops": round(sum(as_float(pick(r, "minor_stop_min", default=0.0)) for r in workorders), 2),
            "startup_rejects": round(sum(as_float(pick(r, "startup_reject_min", default=0.0)) for r in workorders), 2),
        }
        priority = sorted(loss_rows, key=lambda row: -row["downtime_minutes"])
        fallback = {
            "summary": f"Top fault {priority[0]['fault'] if priority else 'none'}; MTBF {mtbf} min, MTTR {mttr} min",
            "recommendations": ["repeated faults need root-cause work, not part replacement"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是设备可靠性工程师，按六大损失分析，重复故障建议根因。",
            user=to_json(priority[:10]),
            fallback=fallback,
        )
        md = to_markdown(
            "设备 OEE 损失分析",
            {
                "摘要": note.get("summary", ""),
                "损失模型": loss_model,
                "六大损失": loss_categories,
                "Top 故障": priority,
            },
        )
        return [("oee-loss.md", md), ("maintenance-priority.csv", to_csv(priority))], tokens


class SpareForecast(DomainHandler):
    name = "spare_forecast"
    us = ("US-341",)
    required = ("consumption",)
    description = "备件需求预测、库存风险与工装剩余寿命（不下采购单）"

    async def run(self, inputs, ctx, step):
        consumption = as_records(inputs.get("consumption"))
        inventory = as_records(inputs.get("inventory"))
        tooling = as_records(inputs.get("tooling"))
        horizon = as_int(inputs.get("horizon") or ctx_param(ctx, "horizon_months", 3), 3)
        stock = {
            as_text(pick(item, "part", "id", default="")): as_float(pick(item, "qty", "on_hand", default=0.0))
            for item in inventory
        }
        safety = {
            as_text(pick(item, "part", "id", default="")): as_float(pick(item, "safety", default=0.0))
            for item in inventory
        }
        rows = []
        for record in consumption:
            part = as_text(pick(record, "part", "spare", "id", default=""))
            monthly = [as_float(v) for v in (pick(record, "monthly", "history", default=[] ) or [])]
            forecast = round(mean(monthly) * horizon, 2) if monthly else 0.0
            on_hand = stock.get(part, 0.0)
            risk = "high" if on_hand < forecast else ("medium" if on_hand < forecast * 1.2 else "low")
            rows.append(
                {
                    "part": part,
                    "factory": as_text(pick(record, "factory", default="")),
                    "forecast": forecast,
                    "on_hand": on_hand,
                    "safety_stock": safety.get(part, 0.0),
                    "risk": risk,
                    "suggested_qty": round(max(0.0, forecast - on_hand + safety.get(part, 0.0)), 2),
                    "auto_purchase": False,
                }
            )
        tooling_rows = []
        for record in tooling:
            uses = as_float(pick(record, "uses", "used", default=0.0))
            life = as_float(pick(record, "life", "rated_life", default=0.0))
            monthly_use = as_float(pick(record, "monthly_use", default=0.0)) or 1.0
            remaining = max(0.0, life - uses)
            tooling_rows.append(
                {
                    "tooling": as_text(pick(record, "id", "tooling", default="")),
                    "factory": as_text(pick(record, "factory", default="")),
                    "uses": uses,
                    "life": life,
                    "remaining": remaining,
                    "months_to_replacement": round(remaining / monthly_use, 1),
                    "replacement_window": f"{max(1, int(remaining / monthly_use) - 1)}-{int(remaining / monthly_use) + 1} months",
                }
            )
        fallback = {
            "summary": f"{sum(1 for r in rows if r['risk'] == 'high')} high-risk spares; no purchase order created",
            "recommendations": ["confirm tooling replacement window with production planning"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是设备备件管理专家，只给建议量，不自动下采购单。",
            user=to_json({"spares": rows, "tooling": tooling_rows}),
            fallback=fallback,
        )
        md = to_markdown(
            "工装寿命评估",
            {"摘要": note.get("summary", ""), "工装": tooling_rows},
        )
        return [("spare-forecast.xlsx", to_csv(rows)), ("tooling-life.md", md)], tokens


class HazardClassification(DomainHandler):
    name = "hazard_classification"
    us = ("US-342",)
    required = ("hazards",)
    description = "隐患分类分级、法规条款匹配与法规时效闸门"

    async def run(self, inputs, ctx, step):
        hazards = as_records(inputs.get("hazards"))
        regulations = as_records(inputs.get("regs"))
        freshness = bool(inputs.get("freshness", True))
        regs_by_category: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for regulation in regulations:
            regs_by_category[as_text(pick(regulation, "category", default=""))].append(regulation)
        rows = []
        for hazard in hazards:
            category = as_text(pick(hazard, "category", "type", default="")).lower()
            if not category:
                text = to_json(hazard).lower()
                category = next(
                    (name for name in ("electrical", "fire", "chemical", "health", "mechanical") if name in text),
                    "mechanical",
                )
            severity = as_int(pick(hazard, "severity", "S", default=3), 3)
            likelihood = as_int(pick(hazard, "likelihood", "L", default=3), 3)
            score = severity * likelihood
            level = "high" if score >= 16 else ("medium" if score >= 9 else "low")
            matching = regs_by_category.get(category) or regs_by_category.get("all", [])
            stale = False
            clauses = []
            for regulation in matching:
                effective = as_text(pick(regulation, "effective", "date", default=""))
                clauses.append(as_text(pick(regulation, "clause", "id", default="")))
                try:
                    if effective and date.fromisoformat(effective[:10]) < date(2019, 1, 1):
                        stale = True
                except ValueError:
                    stale = True
                stale = stale or bool(pick(regulation, "stale", default=False))
            conclusion = "paused_due_to_stale_regulation" if stale and freshness else "classified"
            rows.append(
                {
                    "hazard": as_text(pick(hazard, "id", default="")),
                    "factory": as_text(pick(hazard, "factory", default="")),
                    "category": category,
                    "severity": severity,
                    "likelihood": likelihood,
                    "score": score,
                    "level": level,
                    "clauses": ";".join(filter(None, clauses)),
                    "stale_regulation": stale,
                    "conclusion": conclusion,
                }
            )
        fallback = {
            "summary": f"{len(rows)} hazards classified; stale regulations pause conclusions",
            "recommendations": ["update regulation library before publishing conclusions"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 EHS 法规符合性专家，法规过期时暂停结论。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("hazard-classification.xlsx", to_csv(rows))], tokens


class CarbonAccounting(DomainHandler):
    name = "carbon_accounting"
    us = ("US-343",)
    required = ("energy",)
    description = "范围一/二/三碳排核算、数据缺口与减排情景"

    async def run(self, inputs, ctx, step):
        energy = as_records(inputs.get("energy"))
        logistics = as_records(inputs.get("logistics"))
        procurement = as_records(inputs.get("procurement"))
        scopes = [as_text(s) for s in (inputs.get("scopes") or ["scope1", "scope2", "scope3"])]
        rows = []
        for record in energy:
            scope = as_text(pick(record, "scope", default="scope1"))
            if scope not in scopes:
                continue
            amount = as_float(pick(record, "kwh", "amount", "fuel", default=0.0))
            factor = as_float(pick(record, "factor", "emission_factor", default=0.0))
            rows.append(
                {
                    "factory": as_text(pick(record, "factory", default="")),
                    "scope": scope,
                    "activity": as_text(pick(record, "activity", "source", default="energy")),
                    "amount": amount,
                    "factor": factor,
                    "emissions_tco2e": round(amount * factor / 1000, 4),
                    "factor_source": as_text(pick(record, "factor_source", default="")),
                }
            )
        for record in logistics:
            if "scope3" not in scopes:
                continue
            amount = as_float(pick(record, "km", "amount", default=0.0))
            factor = as_float(pick(record, "factor", default=0.0))
            rows.append(
                {
                    "factory": as_text(pick(record, "factory", default="")),
                    "scope": "scope3",
                    "activity": "logistics",
                    "amount": amount,
                    "factor": factor,
                    "emissions_tco2e": round(amount * factor / 1000, 4),
                    "factor_source": as_text(pick(record, "factor_source", default="")),
                }
            )
        for record in procurement:
            if "scope3" not in scopes:
                continue
            amount = as_float(pick(record, "spend", "amount", default=0.0))
            factor = as_float(pick(record, "factor", default=0.0))
            rows.append(
                {
                    "factory": as_text(pick(record, "factory", default="")),
                    "scope": "scope3",
                    "activity": "procurement",
                    "amount": amount,
                    "factor": factor,
                    "emissions_tco2e": round(amount * factor / 1000, 4),
                    "factor_source": as_text(pick(record, "factor_source", default="")),
                }
            )
        totals = Counter()
        gaps = []
        for row in rows:
            totals[row["scope"]] += row["emissions_tco2e"]
            if not row["factor"]:
                gaps.append(f"{row['factory']}/{row['activity']}: missing emission factor")
        total = round(sum(totals.values()), 4)
        rows.append(
            {
                "factory": "TOTAL",
                "scope": "all",
                "activity": "total",
                "amount": None,
                "factor": None,
                "emissions_tco2e": total,
                "factor_source": "",
            }
        )
        scenarios = [
            {"scenario": f"reduce_{pct}pct", "target_tco2e": round(total * (1 - pct / 100), 4)}
            for pct in (10, 20, 30)
        ]
        fallback = {
            "summary": f"total {total} tCO2e across {len(rows)} activities; {len(gaps)} data gaps",
            "recommendations": ["external disclosure requires EHS and finance review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是企业碳核算专家，缺失计量给区间，不伪造数据。",
            user=to_json({"totals": dict(totals), "gaps": gaps}),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        md = to_markdown(
            "碳排数据缺口",
            {"缺口": gaps or ["none"], "情景": scenarios, "排放因子说明": "因子来源随行记录。"},
        )
        return [("carbon-accounting.xlsx", to_csv(rows)), ("data-gaps.md", md)], tokens