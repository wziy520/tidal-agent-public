"""Manufacturing IT, logistics, IE and SQE handlers (US-344..352)."""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from datetime import date
from typing import Any

import yaml

from domain_handlers.mfg.support import (
    DomainHandler,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_records,
    as_text,
    ctx_param,
    mean,
    narrative,
    pick,
    stdev,
    to_csv,
    to_json,
    to_markdown,
)

SENSITIVE_DESTINATIONS = {"IR", "KP", "SY", "CU"}
REQUIRED_DECLARATION_FIELDS = ("id", "hs_code", "amount", "currency", "origin", "value")


class TraceabilityChainCheck(DomainHandler):
    name = "traceability_chain_check"
    us = ("US-344",)
    required = ("stats",)
    description = "供应商批次→来料→上线→VIN 全链路断链核对与受影响 VIN"

    async def run(self, inputs, ctx, step):
        stats = as_records(inputs.get("stats"))
        sample_top_n = as_int(inputs.get("sample_top_n") or ctx_param(ctx, "sample_top_n", 50), 50)
        factories = [as_text(f) for f in (ctx_param(ctx, "factories", []) or [])]
        rows = []
        for record in stats:
            factory = as_text(pick(record, "factory", "plant", default=""))
            if factories and factory and factory not in factories:
                continue
            links = [as_text(link) for link in as_list(pick(record, "links", default=[]))]
            required = [as_text(link) for link in as_list(pick(record, "required_links", default=[]))]
            required = required or ["receiving", "line", "vin"]
            missing = [link for link in required if link not in links]
            vin = as_text(pick(record, "vin", default=""))
            rows.append(
                {
                    "batch": as_text(pick(record, "batch", "lot", default="")),
                    "supplier": as_text(pick(record, "supplier", default="")),
                    "factory": factory,
                    "vin": vin,
                    "links": ";".join(links),
                    "missing_links": ";".join(missing),
                    "complete": not missing,
                }
            )
        rows.sort(key=lambda row: (row["complete"], row["batch"]))
        rows = rows[:sample_top_n] if sample_top_n else rows
        broken = [row for row in rows if not row["complete"]]
        affected: dict[str, list[str]] = defaultdict(list)
        for row in broken:
            if row["vin"]:
                affected[row["batch"]].append(row["vin"])
        ranges = {
            batch: {"first": min(vins), "last": max(vins), "count": len(vins)}
            for batch, vins in affected.items()
        }
        fallback = {
            "summary": f"{len(broken)} broken trace chains of {len(rows)} sampled",
            "recommendations": ["only return records inside the requester factory scope"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是制造追溯数据工程师，越权只返回本厂数据。",
            user=to_json(ranges),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("trace-gaps.xlsx", to_csv(rows))], tokens


class DataQualityRules(DomainHandler):
    name = "data_quality_rules"
    us = ("US-346",)
    required = ("specs",)
    description = "完整性/唯一性/时效性/枚举规则生成与试跑（不写生产表）"

    async def run(self, inputs, ctx, step):
        specs = as_records(inputs.get("specs"))
        samples = as_records(inputs.get("samples"))
        rule_types = [as_text(t) for t in (inputs.get("types") or ["completeness", "uniqueness", "timeliness", "enum"])]
        sample_rows: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for sample in samples:
            table = as_text(pick(sample, "table", default=""))
            sample_rows[table].extend(as_records(pick(sample, "rows", "records", default=[])))
        rows = []
        rules = []
        for spec in specs:
            table = as_text(pick(spec, "table", default=""))
            columns = as_records(pick(spec, "columns", default=[]))
            records = sample_rows.get(table, [])
            for column in columns:
                name = as_text(pick(column, "name", "column", default=""))
                if not name:
                    continue
                values = [record.get(name) for record in records]
                if "completeness" in rule_types and not bool(pick(column, "nullable", default=True)):
                    nulls = sum(1 for value in values if value in (None, ""))
                    rows.append(
                        {
                            "table": table,
                            "column": name,
                            "rule": "not_null",
                            "violations": nulls,
                            "status": "fail" if nulls else "pass",
                        }
                    )
                    rules.append({"table": table, "column": name, "type": "completeness", "expression": f"{name} IS NOT NULL"})
                if "uniqueness" in rule_types and bool(pick(column, "unique", default=False)):
                    counter = Counter(as_text(value) for value in values if value not in (None, ""))
                    duplicates = sum(count - 1 for count in counter.values() if count > 1)
                    rows.append(
                        {
                            "table": table,
                            "column": name,
                            "rule": "unique",
                            "violations": duplicates,
                            "status": "fail" if duplicates else "pass",
                        }
                    )
                    rules.append({"table": table, "column": name, "type": "uniqueness", "expression": f"{name} IS UNIQUE"})
                if "enum" in rule_types and as_list(pick(column, "enum", "allowed", default=[])):
                    allowed = {as_text(v) for v in as_list(pick(column, "enum", "allowed", default=[]))}
                    invalid = sum(1 for value in values if value not in (None, "") and as_text(value) not in allowed)
                    rows.append(
                        {
                            "table": table,
                            "column": name,
                            "rule": "enum",
                            "violations": invalid,
                            "status": "fail" if invalid else "pass",
                        }
                    )
                    rules.append(
                        {"table": table, "column": name, "type": "enum", "allowed": sorted(allowed)}
                    )
                if "timeliness" in rule_types and bool(pick(column, "timestamp", default=False)):
                    stamps = []
                    for value in values:
                        try:
                            stamps.append(date.fromisoformat(as_text(value)[:10]))
                        except ValueError:
                            continue
                    stale = sum(1 for stamp in stamps if (date(2026, 11, 22) - stamp).days > 30)
                    rows.append(
                        {
                            "table": table,
                            "column": name,
                            "rule": "timeliness",
                            "violations": stale,
                            "status": "fail" if stale else "pass",
                        }
                    )
                    rules.append({"table": table, "column": name, "type": "timeliness", "max_lag_days": 30})
        if not rows:
            rows = [{"table": "", "column": "", "rule": "none", "violations": 0, "status": "no_data"}]
        rules_yaml = yaml.safe_dump({"rules": rules}, sort_keys=False, allow_unicode=True)
        fallback = {
            "summary": f"{len(rules)} rules generated, {sum(1 for r in rows if r['status'] == 'fail')} failing checks",
            "recommendations": ["fix upstream interface before enabling production write-back"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是数据质量规则专家，只输出建议，不写生产表。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("dq-report.xlsx", to_csv(rows)), ("rules.yaml", rules_yaml)], tokens


class InventoryReconcile(DomainHandler):
    name = "inventory_reconcile"
    us = ("US-347",)
    required = ("inv",)
    description = "入厂物流/线边库存账实差异、安全库存与补货建议（不下单）"

    async def run(self, inputs, ctx, step):
        inventory = as_records(inputs.get("inv"))
        consumption = as_records(inputs.get("cons"))
        arrivals = as_records(inputs.get("arrivals"))
        consumed: dict[tuple[str, str], float] = defaultdict(float)
        for record in consumption:
            key = (as_text(pick(record, "warehouse", "wh", default="")), as_text(pick(record, "part", default="")))
            consumed[key] += as_float(pick(record, "qty", "consumption", default=0.0))
        arrived: dict[tuple[str, str], float] = defaultdict(float)
        for record in arrivals:
            key = (as_text(pick(record, "warehouse", "wh", default="")), as_text(pick(record, "part", default="")))
            arrived[key] += as_float(pick(record, "qty", "arrived", default=0.0))
        rows = []
        for record in inventory:
            warehouse = as_text(pick(record, "warehouse", "wh", default=""))
            part = as_text(pick(record, "part", default=""))
            on_hand = as_float(pick(record, "qty", "on_hand", default=0.0))
            expected = arrived.get((warehouse, part), 0.0) - consumed.get((warehouse, part), 0.0)
            diff = round(on_hand - expected, 2)
            safety = as_float(pick(record, "safety", "safety_stock", default=0.0))
            replenish = round(max(0.0, safety - on_hand + consumed.get((warehouse, part), 0.0)), 2)
            rows.append(
                {
                    "warehouse": warehouse,
                    "part": part,
                    "on_hand": on_hand,
                    "expected": round(expected, 2),
                    "difference": diff,
                    "difference_rate": round(diff / expected, 4) if expected else None,
                    "safety_stock": safety,
                    "below_safety": on_hand < safety,
                    "replenish_qty": replenish,
                    "packaging": as_text(pick(record, "packaging", default="")),
                    "auto_replenish": False,
                }
            )
        fallback = {
            "summary": f"{sum(1 for r in rows if r['difference'])} inventory differences; replenishment is advisory",
            "recommendations": ["align packaging master data before ordering"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是入厂物流计划专家，只给补货量与最晚到货建议，不自动下单。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("inventory-gap.xlsx", to_csv(rows))], tokens


class CustomsPrecheck(DomainHandler):
    name = "customs_precheck"
    us = ("US-348",)
    required = ("declarations",)
    description = "关务单据字段/金额/HS 归类预检、出口管制转 EC 与证照时限"

    async def run(self, inputs, ctx, step):
        declarations = as_records(inputs.get("declarations"))
        orders = as_records(inputs.get("orders"))
        shipments = as_records(inputs.get("shipments"))
        countries = {as_text(c).upper() for c in (inputs.get("countries") or [])}
        orders_by_id = {
            as_text(pick(order, "id", "order_id", default="")): order for order in orders
        }
        rows = []
        for declaration in declarations:
            missing = [field for field in REQUIRED_DECLARATION_FIELDS if not pick(declaration, field, default=None)]
            amount = as_float(pick(declaration, "amount", "value", default=0.0))
            order_id = as_text(pick(declaration, "order", "order_id", default=""))
            order = orders_by_id.get(order_id, {})
            order_amount = as_float(pick(order, "amount", "value", default=amount))
            amount_mismatch = bool(order) and order_amount and abs(amount - order_amount) / order_amount > 0.01
            hs_code = as_text(pick(declaration, "hs_code", default=""))
            hs_suspicion = len(hs_code) < 6
            destination = as_text(pick(declaration, "country", "destination", default="")).upper()
            if not destination:
                shipment = next(
                    (s for s in shipments if as_text(pick(s, "order", default="")) == order_id), {}
                )
                destination = as_text(pick(shipment, "country", default="")).upper()
            export_control = destination in SENSITIVE_DESTINATIONS or destination in countries and destination in SENSITIVE_DESTINATIONS
            origin_cert = bool(pick(declaration, "origin_certificate", default=False))
            rows.append(
                {
                    "declaration": as_text(pick(declaration, "id", default="")),
                    "destination": destination,
                    "missing_fields": ";".join(missing),
                    "amount_mismatch": amount_mismatch,
                    "hs_code": hs_code,
                    "hs_suspicion": hs_suspicion,
                    "export_control": export_control,
                    "origin_certificate_missing": not origin_cert,
                    "origin_deadline": "before_shipment" if not origin_cert else "",
                }
            )
        fallback = {
            "summary": f"{len(rows)} declarations prechecked; export-control items route to EC",
            "recommendations": ["licence determination required for controlled destinations"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是关务合规预检专家，涉出口管制转 EC 复核。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown(
            "关务单据预检",
            {"摘要": note.get("summary", ""), "单据": rows},
        )
        return [("customs-precheck.md", md)], tokens


class LineBalanceAnalysis(DomainHandler):
    name = "line_balance_analysis"
    us = ("US-349",)
    required = ("times",)
    description = "节拍/平衡率/瓶颈/人员配置与稳定性重测样本量"

    async def run(self, inputs, ctx, step):
        times = as_records(inputs.get("times"))
        takt = as_float(inputs.get("takt") or ctx_param(ctx, "takt_target", 60.0), 60.0)
        stability = as_float(inputs.get("stability") or 0.2, 0.2)
        by_line: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for record in times:
            by_line[as_text(pick(record, "line", default=""))].append(record)
        rows = []
        details: list[dict[str, Any]] = []
        for line, records in sorted(by_line.items()):
            station_means = []
            unstable = []
            for record in records:
                values = [as_float(v) for v in as_list(pick(record, "seconds", "values", default=[]))]
                if not values:
                    continue
                avg = mean(values)
                cv = stdev(values) / avg if avg else 0.0
                station_means.append(avg)
                details.append(
                    {
                        "line": line,
                        "process": as_text(pick(record, "process", default="")),
                        "mean_seconds": round(avg, 2),
                        "cv": round(cv, 3),
                        "bottleneck": False,
                    }
                )
                if cv > stability:
                    sample_size = math.ceil((1.96 * (stdev(values) or 1.0) / (0.05 * avg or 1.0)) ** 2)
                    unstable.append(
                        {
                            "process": as_text(pick(record, "process", default="")),
                            "cv": round(cv, 3),
                            "retest_sample_size": sample_size,
                        }
                    )
            if not station_means:
                continue
            bottleneck = max(station_means)
            for detail in details:
                if detail["line"] == line and detail["mean_seconds"] == round(bottleneck, 2):
                    detail["bottleneck"] = True
            balance_rate = round(sum(station_means) / (bottleneck * len(station_means)), 4)
            staffing = math.ceil(sum(station_means) / takt) if takt else 0
            rows.append(
                {
                    "line": line,
                    "stations": len(station_means),
                    "takt_target": takt,
                    "bottleneck_seconds": round(bottleneck, 2),
                    "balance_rate": balance_rate,
                    "suggested_staff": staffing,
                    "unstable_processes": len(unstable),
                    "retest": unstable,
                }
            )
        fallback = {
            "summary": f"{len(rows)} lines analysed; bottleneck and balance rate reported",
            "recommendations": ["unstable measurements require retest; tooling changes need joint review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是工业工程产线平衡专家，波动大时要求重测并给样本量。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown(
            "产线瓶颈分析",
            {"摘要": note.get("summary", ""), "线体": rows, "工序明细": details},
        )
        return [("line-balance.xlsx", to_csv(rows)), ("bottleneck.md", md)], tokens


class LayoutOptimization(DomainHandler):
    name = "layout_optimization"
    us = ("US-350",)
    required = ("layout",)
    description = "3 套布局候选（搬运距离/面积/投资）与消防净宽强制校验"

    async def run(self, inputs, ctx, step):
        layout = as_dict(inputs.get("layout"))
        stations = as_records(layout.get("stations", []))
        aisles = as_records(layout.get("aisles", []))
        logistics = as_records(inputs.get("logistics"))
        wip = as_records(inputs.get("wip"))
        required_width = as_float(
            as_dict(inputs.get("fire_code")).get("min_aisle_m", 1.5), 1.5
        )
        narrow = [
            as_text(pick(aisle, "id", default=""))
            for aisle in aisles
            if as_float(pick(aisle, "width_m", default=0.0)) < required_width
        ]
        base_area = sum(as_float(pick(station, "area_m2", default=0.0)) for station in stations)
        base_distance = sum(as_float(pick(item, "distance_m", default=0.0)) for item in logistics)
        base_invest = 0.0
        options = [
            {
                "option": "as_is",
                "distance_m": round(base_distance, 2),
                "area_m2": round(base_area, 2),
                "investment_cny": base_invest,
                "fire_compliant": not narrow,
                "risk": "fire_aisle_violation" if narrow else "",
            },
            {
                "option": "compact",
                "distance_m": round(base_distance * 0.85, 2),
                "area_m2": round(base_area * 0.8, 2),
                "investment_cny": round(base_area * 1200, 2),
                "fire_compliant": not narrow,
                "risk": "fire_aisle_violation" if narrow else "requires_wip_reduction",
            },
            {
                "option": "flow",
                "distance_m": round(base_distance * 0.7, 2),
                "area_m2": round(base_area * 0.9, 2),
                "investment_cny": round(base_area * 1800, 2),
                "fire_compliant": not narrow,
                "risk": "fire_aisle_violation" if narrow else "requires_conveyor_investment",
            },
        ]
        md = to_markdown(
            "布局优化候选",
            {
                "消防净宽校验": {"required_m": required_width, "narrow_aisles": narrow or ["none"]},
                "方案": options,
                "WIP 记录": len(wip),
            },
        )
        fallback = {
            "summary": f"3 layout options; fire compliance {'failed' if narrow else 'passed'}",
            "recommendations": ["do not adopt non-compliant options regardless of savings"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是工厂布局与精益改善专家，消防净宽为强制项。",
            user=to_json(options),
            fallback=fallback,
        )
        md += f"\n> {note.get('summary', '')}\n"
        return [("layout-options.md", md)], tokens


class SupplierAuditReport(DomainHandler):
    name = "supplier_audit_report"
    us = ("US-351",)
    required = ("records",)
    description = "供应商审核 200 检查项三态、NCR 分级与安全件 48h 围堵"

    async def run(self, inputs, ctx, step):
        records = as_records(inputs.get("records"))
        checklist = as_records(inputs.get("checklist"))
        photos = as_records(inputs.get("photos"))
        rows = []
        ncr = []
        items = checklist or records
        for item in items:
            status = as_text(pick(item, "status", "result", default="pass")).lower()
            if status not in {"pass", "minor", "major"}:
                status = "major" if as_text(pick(item, "severity", default="")).lower() in {"major", "critical"} else "minor"
            safety = bool(pick(item, "safety", "safety_part", default=False))
            evidence = as_text(pick(item, "evidence", "photo", default=""))
            if not evidence and photos:
                evidence = as_text(pick(photos[0], "id", "path", default=""))
            rows.append(
                {
                    "item": as_text(pick(item, "id", "check", "question", default="")),
                    "status": status,
                    "safety_part": safety,
                    "evidence": evidence,
                }
            )
            if status != "pass":
                ncr.append(
                    {
                        "item": rows[-1]["item"],
                        "severity": status,
                        "containment": "48h" if safety and status == "major" else "standard",
                        "evidence": evidence,
                    }
                )
        counts = Counter(row["status"] for row in rows)
        fallback = {
            "summary": f"{counts.get('pass', 0)} pass, {counts.get('minor', 0)} minor, {counts.get('major', 0)} major",
            "recommendations": ["SQE supervisor and procurement co-sign before sending to supplier"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是供应商质量审核专家，安全件重大不符合要求 48h 围堵。",
            user=to_json(ncr),
            fallback=fallback,
        )
        md = to_markdown(
            "供应商审核报告",
            {"摘要": note.get("summary", ""), "检查项": rows, "NCR": ncr or ["none"]},
        )
        return [("audit-report.md", md), ("ncr-list.xlsx", to_csv(ncr))], tokens


class IncomingQualityTrend(DomainHandler):
    name = "incoming_quality_trend"
    us = ("US-352",)
    required = ("incoming",)
    description = "来料批次合格率趋势、Top 不良排名与索赔证据链"

    async def run(self, inputs, ctx, step):
        incoming = as_records(inputs.get("incoming"))
        defects = as_records(inputs.get("defects"))
        batches = as_records(inputs.get("batches"))
        months = as_int(inputs.get("months") or 6, 6)
        threshold = as_float(inputs.get("claim_threshold") or ctx_param(ctx, "claim_threshold", 0.8), 0.8)
        rows = []
        for record in incoming:
            qty = as_float(pick(record, "qty", "quantity", default=0.0))
            defect_count = as_float(pick(record, "defects", "defect_qty", default=0.0))
            pass_rate = round(1 - defect_count / qty, 4) if qty else None
            rows.append(
                {
                    "supplier": as_text(pick(record, "supplier", default="")),
                    "lot": as_text(pick(record, "lot", "batch", default="")),
                    "month": as_text(pick(record, "month", default="")),
                    "qty": qty,
                    "defects": defect_count,
                    "pass_rate": pass_rate,
                }
            )
        defect_counter = Counter(
            (as_text(pick(record, "supplier", default="")), as_text(pick(record, "defect", default="")))
            for record in defects
        )
        line_stop_minutes = sum(as_float(pick(record, "line_stop_min", default=0.0)) for record in defects)
        supplier_rank = []
        for supplier in sorted({row["supplier"] for row in rows}):
            supplier_rows = [row for row in rows if row["supplier"] == supplier]
            rates = [row["pass_rate"] for row in supplier_rows if row["pass_rate"] is not None]
            supplier_rank.append(
                {
                    "supplier": supplier,
                    "lots": len(supplier_rows),
                    "avg_pass_rate": round(mean(rates), 4) if rates else None,
                    "top_defect": next(
                        (defect for (sup, defect), _ in defect_counter.most_common() if sup == supplier),
                        "",
                    ),
                }
            )
        supplier_rank.sort(key=lambda row: (row["avg_pass_rate"] is None, row["avg_pass_rate"] or 0))
        evidence_count = len(batches) + len(defects)
        evidence_score = round(min(1.0, evidence_count / 5), 2)
        claim_recommended = evidence_score >= threshold and any(row["defects"] for row in rows)
        payload = {
            "months": months,
            "ranking": supplier_rank,
            "line_stop_hours": round(line_stop_minutes / 60, 2),
            "evidence_score": evidence_score,
            "claim_recommended": claim_recommended,
            "not_recommended_reason": ""
            if claim_recommended
            else "insufficient evidence or no defects",
        }
        fallback = {
            "summary": f"{len(rows)} lots; claim {'recommended' if claim_recommended else 'not recommended'}",
            "recommendations": ["photo indexes must support any claim"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是供应商质量索赔分析专家，证据不足明确不建议索赔。",
            user=to_json(payload),
            fallback=fallback,
        )
        md = to_markdown(
            "来料质量索赔证据链",
            {
                "摘要": note.get("summary", ""),
                "排名": supplier_rank,
                "停线损失小时": payload["line_stop_hours"],
                "建议": payload,
            },
        )
        return [("incoming-trend.xlsx", to_csv(rows)), ("claim-evidence.md", md)], tokens