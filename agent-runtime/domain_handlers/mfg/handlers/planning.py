"""Production planning, procurement and contract handlers (US-333..336, US-359)."""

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
    pick,
    to_csv,
    to_json,
    to_markdown,
)

EXCHANGE_RATE = {"CNY": 1.0, "USD": 7.2, "EUR": 7.8, "JPY": 0.048}
VAT_RATE = 0.13


class ProductionPlanning(DomainHandler):
    name = "production_planning"
    us = ("US-333", "US-334")
    required = ("mode",)
    description = "多工厂多情景排产与插单/缺料影响（扣维护窗、给风险区间、不改排产）"

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "scenario"))
        if mode == "insert":
            return await self._insert(inputs, ctx, step)
        return await self._scenario(inputs, ctx, step)

    async def _scenario(self, inputs, ctx, step):
        orders = as_records(inputs.get("orders"))
        capacity = as_records(inputs.get("capacity"))
        materials = as_records(inputs.get("materials"))
        scenarios = [as_text(s) for s in fan_out_values(inputs, ctx, "scenario_set")] or [
            "delivery_first",
            "cost_first",
            "balanced",
        ]
        horizon = as_int(inputs.get("horizon") or ctx_param(ctx, "horizon_days", 30), 30)
        available = {}
        for record in capacity:
            factory = as_text(pick(record, "factory", "plant", default=""))
            hours = as_float(pick(record, "hours", "capacity_hours", default=0.0))
            maintenance = as_float(pick(record, "maintenance", "maintenance_hours", default=0.0))
            available[factory] = max(0.0, hours - maintenance)
        material_available = {
            as_text(pick(m, "id", "material", "part", default="")): as_float(
                pick(m, "available", "qty", default=0.0)
            )
            for m in materials
        }
        rows = []
        for scenario in scenarios:
            if scenario == "delivery_first":
                ordered = sorted(orders, key=lambda o: (as_int(pick(o, "due", "due_days", default=999), 999),))
            elif scenario == "cost_first":
                ordered = sorted(orders, key=lambda o: as_float(pick(o, "cost", default=0.0)))
            else:
                ordered = sorted(
                    orders,
                    key=lambda o: (
                        as_int(pick(o, "due", default=999), 999) / max(1.0, as_float(pick(o, "cost", default=1.0))),
                    ),
                )
            by_factory: dict[str, dict[str, float]] = defaultdict(lambda: {"qty": 0.0, "hours": 0.0})
            material_required: dict[str, float] = defaultdict(float)
            for order in ordered:
                factory = as_text(pick(order, "factory", "plant", default=next(iter(available), "")))
                qty = as_float(pick(order, "qty", "quantity", default=0.0))
                hours = as_float(pick(order, "hours", default=qty * 0.1))
                by_factory[factory]["qty"] += qty
                by_factory[factory]["hours"] += hours
                material = as_text(pick(order, "material", "part", default=""))
                if material:
                    material_required[material] += as_float(pick(order, "material_qty", default=qty * 0.01))
            for factory, load in sorted(by_factory.items()):
                cap = available.get(factory, 0.0)
                utilization = round(load["hours"] / cap, 4) if cap else None
                shortages = {
                    material: round(max(0.0, required - material_available.get(material, 0.0)), 2)
                    for material, required in material_required.items()
                }
                risk = max(shortages.values(), default=0.0)
                rows.append(
                    {
                        "scenario": scenario,
                        "factory": factory,
                        "horizon_days": horizon,
                        "available_hours": round(cap, 2),
                        "demand_hours": round(load["hours"], 2),
                        "utilization": utilization,
                        "overloaded": bool(cap and load["hours"] > cap),
                        "material_risk": "high" if risk > 0 else "low",
                        "risk_interval": [round(risk, 2), round(risk * 1.2, 2)] if risk else [0.0, 0.0],
                        "on_time_estimate": round(max(0.0, 1.0 - max(0.0, (utilization or 1.0) - 1.0)), 3),
                    }
                )
        fallback = {
            "summary": f"{len(rows)} scenario/factory plans; maintenance capacity deducted",
            "recommendations": ["material assumptions incomplete where risk interval > 0; no automatic schedule write-back"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是汽车生产计划专家，只给建议，不修改排产系统。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("plan-scenarios.xlsx", to_csv(rows))], tokens

    async def _insert(self, inputs, ctx, step):
        order = as_dict(inputs.get("order"))
        schedule = as_records(inputs.get("schedule"))
        inventory = as_records(inputs.get("inventory"))
        eta = as_records(inputs.get("eta"))
        qty = as_float(pick(order, "qty", "quantity", default=0.0))
        required_hours = as_float(pick(order, "hours", default=qty * 0.1))
        used_hours = sum(as_float(pick(item, "hours", default=as_float(pick(item, "qty", default=0.0)) * 0.1)) for item in schedule)
        available_hours = as_float(pick(order, "available_hours", default=100.0))
        capacity_ok = used_hours + required_hours <= available_hours
        part = as_text(pick(order, "material", "part", default=""))
        stock = next(
            (as_float(pick(item, "qty", default=0.0)) for item in inventory if as_text(pick(item, "part", default="")) == part),
            0.0,
        )
        safety = next(
            (as_float(pick(item, "safety", default=0.0)) for item in inventory if as_text(pick(item, "part", default="")) == part),
            0.0,
        )
        eta_days = next(
            (as_int(pick(item, "eta_days", default=0), 0) for item in eta if as_text(pick(item, "part", default="")) == part),
            0,
        )
        material_ok = stock >= qty * 0.01 + safety
        if capacity_ok and material_ok:
            decision = "can_insert"
        elif capacity_ok or material_ok:
            decision = "needs_adjustment"
        else:
            decision = "cannot_insert"
        result = {
            "order": as_text(pick(order, "id", default="")),
            "decision": decision,
            "capacity_ok": capacity_ok,
            "material_ok": material_ok,
            "required_hours": round(required_hours, 2),
            "available_hours": round(available_hours - used_hours, 2),
            "stock": stock,
            "safety_stock": safety,
            "eta_days": eta_days,
            "cost": round(required_hours * as_float(pick(order, "hourly_cost", default=200.0)), 2),
            "alternatives": [
                "split_order" if not material_ok else "",
                "outsource" if not capacity_ok else "",
                "expedite_material" if eta_days > 0 else "",
            ],
        }
        fallback = {
            "summary": f"insert decision: {decision}",
            "recommendations": ["do not modify MES schedule automatically"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是生产计划插单评估专家，关键料 ETA 晚时给替代或拆单建议。",
            user=to_json(result),
            fallback=fallback,
        )
        md = to_markdown("插单影响评估", {"摘要": note.get("summary", ""), "评估": result})
        return [("insert-order-impact.md", md)], tokens


class QuoteNormalizeCompare(DomainHandler):
    name = "quote_normalize_compare"
    us = ("US-335",)
    required = ("quotes",)
    description = "多币种/含税报价归一化、比价矩阵与异常低价标记"

    async def run(self, inputs, ctx, step):
        quotes = as_records(inputs.get("quotes"))
        items = as_records(inputs.get("items"))
        base = as_text(inputs.get("currency") or ctx_param(ctx, "currency_base", "CNY"))
        tax_basis = as_text(inputs.get("tax") or ctx_param(ctx, "tax_basis", "tax_included"))
        anomaly = as_float(inputs.get("anomaly") or ctx_param(ctx, "anomaly_threshold", 0.3), 0.3)
        authorized = {
            as_text(pick(item, "part", "part_number", default="")): bool(
                pick(item, "authorized", default=True)
            )
            for item in items
        }
        normalized = []
        for quote in quotes:
            part = as_text(pick(quote, "part", "part_number", "item", default=""))
            currency = as_text(pick(quote, "currency", default=base)).upper()
            rate = EXCHANGE_RATE.get(currency, 1.0)
            price = as_float(pick(quote, "price", "unit_price", default=0.0)) * rate
            quote_tax = as_text(pick(quote, "tax", "tax_basis", default=tax_basis))
            if tax_basis == "tax_included" and quote_tax == "tax_excluded":
                price *= 1 + VAT_RATE
            elif tax_basis == "tax_excluded" and quote_tax == "tax_included":
                price /= 1 + VAT_RATE
            normalized.append(
                {
                    "part": part,
                    "supplier": as_text(pick(quote, "supplier", "vendor", default="")),
                    "original_price": as_float(pick(quote, "price", default=0.0)),
                    "currency": currency,
                    "price_base": round(price, 4),
                    "moq": as_int(pick(quote, "moq", default=0), 0),
                    "payment_days": as_int(pick(quote, "payment_days", default=0), 0),
                    "authorized": authorized.get(part, True),
                }
            )
        grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for quote in normalized:
            grouped[quote["part"]].append(quote)
        rows = []
        anomalies = []
        for part, members in sorted(grouped.items()):
            visible = [m for m in members if m["authorized"]]
            prices = [m["price_base"] for m in visible]
            visible_median = sorted(prices)[len(prices) // 2] if prices else 0.0
            for member in members:
                row = dict(member)
                row.update(
                    {
                        "visible": member["authorized"],
                        "min_price": round(min(prices), 4) if prices else None,
                        "median_price": round(visible_median, 4) if prices else None,
                        "max_price": round(max(prices), 4) if prices else None,
                    }
                )
                if not member["authorized"]:
                    row["price_base"] = None
                    row["note"] = "unauthorized category; quote existence only"
                elif len(prices) > 1 and visible_median and member["price_base"] < (1 - anomaly) * visible_median:
                    row["anomaly"] = "abnormally_low"
                    anomalies.append(
                        {
                            "part": part,
                            "supplier": member["supplier"],
                            "price": member["price_base"],
                            "median": visible_median,
                            "action": "cost_review_not_recommendation",
                        }
                    )
                rows.append(row)
        fallback = {
            "summary": f"{len(rows)} normalized quotes, {len(anomalies)} abnormal lows",
            "recommendations": ["abnormally low quotes require cost review, not automatic award"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是采购比价分析专家，显著低价标注成本复核而非推荐。",
            user=to_json(anomalies),
            fallback=fallback,
        )
        return [
            ("quote-matrix.xlsx", to_csv(rows)),
            ("anomalies.json", {"anomalies": anomalies, "narrative": note}),
        ], tokens


class ContractDeviationReview(DomainHandler):
    name = "contract_deviation_review"
    us = ("US-336", "US-359")
    required = ("profile",)
    description = "付款/质保/违约/IP/争议五类条款偏离、供应商风险与出口管制标记"

    HIGH_RISK_MARKERS = ("unlimited", "uncapped", "无上限", "无限")
    EXPORT_MARKERS = ("export", "出口管制", "controlled", "双用途")

    async def run(self, inputs, ctx, step):
        profile = as_text(inputs.get("profile", "legal"))
        contracts = as_records(inputs.get("contracts") or inputs.get("contract"))
        framework = as_dict(inputs.get("template") or inputs.get("framework"))
        template_clauses = as_dict(framework.get("clauses", framework))
        categories = [as_text(c) for c in (inputs.get("categories") or ["payment", "warranty", "liability", "ip", "dispute"])]
        risk_records = as_records(inputs.get("risk"))
        history = as_records(inputs.get("history"))
        rows = []
        for contract in contracts:
            clauses = as_dict(pick(contract, "clauses", default=contract))
            deviations = []
            for category in categories:
                actual = as_text(clauses.get(category, ""))
                expected = as_text(template_clauses.get(category, ""))
                if not actual:
                    deviations.append((category, "missing", "high"))
                elif expected and actual.strip() != expected.strip():
                    level = "high" if any(marker in actual.lower() for marker in self.HIGH_RISK_MARKERS) else "medium"
                    deviations.append((category, "different", level))
                elif any(marker in actual.lower() for marker in self.HIGH_RISK_MARKERS):
                    deviations.append((category, "high_risk_term", "high"))
            text = to_json(contract).lower()
            export_control = any(marker in text for marker in self.EXPORT_MARKERS)
            delay = max(
                (as_int(pick(item, "delivery_delay_days", default=0), 0) for item in history),
                default=0,
            )
            supplier_risks = [
                as_text(pick(item, "risk", "level", default="")) for item in risk_records
            ]
            high_count = sum(1 for _, _, level in deviations if level == "high")
            risk_level = "high" if high_count else ("medium" if deviations else "low")
            for category, deviation, level in deviations:
                rows.append(
                    {
                        "contract": as_text(pick(contract, "id", default="")),
                        "category": category,
                        "deviation": deviation,
                        "level": level,
                        "actual": as_text(clauses.get(category, "")),
                        "expected": as_text(template_clauses.get(category, "")),
                        "export_control": export_control,
                        "supplier_risk": ",".join(filter(None, supplier_risks)),
                        "delivery_delay_days": delay,
                        "risk_level": risk_level,
                    }
                )
        if not rows:
            rows = [
                {
                    "contract": "",
                    "category": "",
                    "deviation": "none",
                    "level": "low",
                    "actual": "",
                    "expected": "",
                    "export_control": False,
                    "supplier_risk": "",
                    "delivery_delay_days": 0,
                    "risk_level": "low",
                }
            ]
        fallback = {
            "summary": f"{len(rows)} clause deviations; lawyer confirmation required",
            "recommendations": ["export-controlled items move to EC review; no external letter generated"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是合同法务审查专家，删除责任上限标高危，需律师确认。",
            user=to_json(rows),
            fallback=fallback,
        )
        if profile == "supplier":
            md = to_markdown(
                "供应商合同风险",
                {
                    "摘要": note.get("summary", ""),
                    "偏离": rows,
                    "交付延迟趋势": mean([r["delivery_delay_days"] for r in rows]),
                },
            )
            return [("contract-risk.md", md)], tokens
        return [("contract-deviation.xlsx", to_csv(rows))], tokens