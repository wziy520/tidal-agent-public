"""Finance and HR domain handlers (US-353..358)."""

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
    narrative,
    percentile,
    pick,
    risk_band,
    to_csv,
    to_json,
    to_markdown,
)

LAYERS = ("material", "labor", "manufacturing", "logistics")


class CostAnalysis(DomainHandler):
    name = "cost_analysis"
    us = ("US-353", "US-354")
    required = ("mode",)
    description = "BOM 成本四层拆解/工厂差异归因与 should-cost 降本机会"

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "breakdown"))
        if mode == "reduction":
            return await self._reduction(inputs, ctx, step)
        return await self._breakdown(inputs, ctx, step)

    async def _breakdown(self, inputs, ctx, step):
        bom = as_records(inputs.get("bom"))
        labor_rates = {
            as_text(pick(record, "factory", default="")): as_float(pick(record, "rate", default=0.0))
            for record in as_records(inputs.get("labor"))
        }
        by_factory: dict[str, dict[str, float]] = defaultdict(lambda: dict.fromkeys(LAYERS, 0.0))
        for record in bom:
            factory = as_text(pick(record, "factory", "plant", default=""))
            for layer in LAYERS:
                by_factory[factory][layer] += as_float(pick(record, layer, default=0.0))
        rows = []
        for factory, layers in sorted(by_factory.items()):
            total = round(sum(layers.values()), 2)
            rows.append(
                {
                    "factory": factory,
                    "model": as_text(inputs.get("model", "")),
                    **{layer: round(value, 2) for layer, value in layers.items()},
                    "total": total,
                    "labor_rate": labor_rates.get(factory),
                }
            )
        base_total = rows[0]["total"] if rows else 0.0
        for row in rows:
            row["delta_vs_base_pct"] = (
                round((row["total"] - base_total) / base_total * 100, 2) if base_total else 0.0
            )
            row["attribution"] = (
                "labor_rate"
                if row.get("labor_rate") and row["labor_rate"] > (rows[0].get("labor_rate") or 0)
                else ("yield_or_distance" if abs(row["delta_vs_base_pct"]) > 10 else "within_threshold")
            )
        fallback = {
            "summary": f"{len(rows)} factory cost breakdowns; differences >10% attributed",
            "recommendations": ["missing values are marked as estimate intervals; project-group only"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是整车成本会计，缺失数据标估算区间，不伪造。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown(
            "工厂成本差异",
            {"摘要": note.get("summary", ""), "差异": rows},
        )
        return [("cost-breakdown.xlsx", to_csv(rows)), ("plant-diff.md", md)], tokens

    async def _reduction(self, inputs, ctx, step):
        bom = as_records(inputs.get("bom"))
        quotes = as_records(inputs.get("quotes"))
        should_cost = inputs.get("should_cost")
        should_map = as_dict(should_cost) if isinstance(should_cost, dict) else {}
        quote_map = {
            as_text(pick(quote, "part", default="")): as_float(pick(quote, "price", default=0.0))
            for quote in quotes
        }
        top_n = as_int(inputs.get("top_n") or ctx_param(ctx, "top_n", 30), 30)
        rows = []
        for record in bom:
            part = as_text(pick(record, "part", "part_number", default=""))
            current = as_float(pick(record, "cost", "price", default=quote_map.get(part, 0.0)))
            target = as_float(
                should_map.get(part, should_map.get("default", 0.0)),
                as_float(pick(record, "should_cost", default=0.0)),
            )
            if target <= 0:
                continue
            opportunity = round(current - target, 2)
            if opportunity <= 0:
                continue
            ratio = opportunity / current if current else 0.0
            rows.append(
                {
                    "part": part,
                    "current_cost": current,
                    "should_cost": target,
                    "opportunity": opportunity,
                    "difficulty": risk_band(ratio, 0.25, 0.1),
                    "owner": as_text(pick(record, "owner", default="procurement")),
                    "requires_design_change": bool(pick(record, "design_change", default=False)),
                }
            )
        rows.sort(key=lambda row: -row["opportunity"])
        rows = rows[:top_n]
        fallback = {
            "summary": f"Top {len(rows)} cost reduction opportunities",
            "recommendations": ["design changes require R&D and quality review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是降本分析专家，报价高于 should-cost 时拆分材料/工艺/利润。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("cost-reduction.xlsx", to_csv(rows))], tokens


class FpnaAnalysis(DomainHandler):
    name = "fpna_analysis"
    us = ("US-355", "US-356")
    required = ("mode",)
    description = "三情景预算/滚动预测与月度预实差异量价费归因"

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "scenario"))
        if mode == "variance":
            return await self._variance(inputs, ctx, step)
        return await self._scenario(inputs, ctx, step)

    async def _scenario(self, inputs, ctx, step):
        actuals = as_records(inputs.get("actuals"))
        assumptions = as_dict(inputs.get("assumptions"))
        horizon = as_int(inputs.get("horizon") or 12, 12)
        scenarios = [as_text(s) for s in (ctx_param(ctx, "scenarios", ["base", "optimistic", "pessimistic"]) or [])]
        growth = as_float(assumptions.get("revenue_growth", 0.05), 0.05)
        cost_growth = as_float(assumptions.get("cost_growth", 0.03), 0.03)
        base_revenue = as_float(pick(actuals[-1], "revenue", default=100.0), 100.0) if actuals else 100.0
        base_cost = as_float(pick(actuals[-1], "cost", default=80.0), 80.0) if actuals else 80.0
        base_expense = as_float(pick(actuals[-1], "expense", default=10.0), 10.0) if actuals else 10.0
        multipliers = {
            "base": (1 + growth, 1 + cost_growth),
            "optimistic": (1 + growth + 0.05, 1 + cost_growth - 0.02),
            "pessimistic": (1 + max(-0.2, growth - 0.10), 1 + cost_growth + 0.03),
        }
        rows = []
        for scenario in scenarios:
            rev_mul, cost_mul = multipliers.get(scenario, (1 + growth, 1 + cost_growth))
            revenue, cost = base_revenue, base_cost
            for month in range(1, horizon + 1):
                revenue *= rev_mul
                cost *= cost_mul
                expense = base_expense * (1.02 ** month)
                rows.append(
                    {
                        "scenario": scenario,
                        "month": month,
                        "revenue": round(revenue, 2),
                        "cost": round(cost, 2),
                        "gross_profit": round(revenue - cost, 2),
                        "expense": round(expense, 2),
                        "cash": round(revenue - cost - expense, 2),
                    }
                )
        fallback = {
            "summary": f"{len(rows)} scenario months across {len(scenarios)} scenarios",
            "recommendations": ["assumption differences are listed, never silently overwritten"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是财务 BP，三情景假设差异必须显式列出。",
            user=to_json({"assumptions": assumptions, "scenarios": scenarios}),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("budget-scenarios.xlsx", to_csv(rows))], tokens

    async def _variance(self, inputs, ctx, step):
        actuals = as_records(inputs.get("actuals"))
        budget = as_records(inputs.get("budget"))
        volume = as_records(inputs.get("volume"))
        budget_by_month = {as_text(pick(b, "month", default="")): b for b in budget}
        volume_by_month = {as_text(pick(v, "month", default="")): v for v in volume}
        rows = []
        for record in actuals:
            month = as_text(pick(record, "month", default=""))
            plan = budget_by_month.get(month, {})
            actual_revenue = as_float(pick(record, "revenue", default=0.0))
            plan_revenue = as_float(pick(plan, "revenue", default=0.0))
            actual_cost = as_float(pick(record, "cost", default=0.0))
            plan_cost = as_float(pick(plan, "cost", default=0.0))
            actual_expense = as_float(pick(record, "expense", default=0.0))
            plan_expense = as_float(pick(plan, "expense", default=0.0))
            actual_volume = as_float(pick(record, "volume", default=pick(volume_by_month.get(month, {}), "volume", default=0.0)))
            plan_volume = as_float(pick(plan, "volume", default=actual_volume))
            plan_price = plan_revenue / plan_volume if plan_volume else 0.0
            actual_price = actual_revenue / actual_volume if actual_volume else 0.0
            volume_effect = round((actual_volume - plan_volume) * plan_price, 2)
            price_effect = round((actual_price - plan_price) * actual_volume, 2)
            rows.append(
                {
                    "month": month,
                    "revenue_variance": round(actual_revenue - plan_revenue, 2),
                    "volume_effect": volume_effect,
                    "price_effect": price_effect,
                    "cost_variance": round(actual_cost - plan_cost, 2),
                    "expense_variance": round(actual_expense - plan_expense, 2),
                    "cash_variance": round(
                        (actual_revenue - actual_cost - actual_expense)
                        - (plan_revenue - plan_cost - plan_expense),
                        2,
                    ),
                    "unexplained": round(
                        (actual_revenue - plan_revenue) - volume_effect - price_effect, 2
                    ),
                }
            )
        fallback = {
            "summary": f"{len(rows)} months analysed with volume/price/cost decomposition",
            "recommendations": ["unexplained variance requires business confirmation"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是财务 BP，量价费归因，无法解释项标待业务确认。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown("月度经营分析", {"摘要": note.get("summary", ""), "差异": rows})
        return [("monthly-analysis.md", md), ("variance.xlsx", to_csv(rows))], tokens


class ResumeScreen(DomainHandler):
    name = "resume_screen"
    us = ("US-357",)
    required = ("resumes",)
    description = "简历-岗位能力匹配排序，仅建议不淘汰，人工确认记录 override"

    async def run(self, inputs, ctx, step):
        resumes = as_records(inputs.get("resumes"))
        jobs = as_records(inputs.get("jobs"))
        human_confirm = bool(inputs.get("human_confirm", True))
        rows = []
        reasons = []
        for job in jobs:
            job_id = as_text(pick(job, "id", "job_id", default=""))
            required_skills = {as_text(s).lower() for s in (pick(job, "skills", "requirements", default=[]) or [])}
            min_years = as_float(pick(job, "min_years", default=0.0))
            candidates = []
            for resume in resumes:
                skills = {as_text(s).lower() for s in (pick(resume, "skills", default=[]) or [])}
                years = as_float(pick(resume, "years", "experience_years", default=0.0))
                if not skills and not years:
                    candidates.append((0.0, resume, "insufficient_information_human_review"))
                    continue
                skill_ratio = len(skills & required_skills) / len(required_skills) if required_skills else 0.0
                experience_ratio = min(1.0, years / min_years) if min_years else 0.5
                score = round(0.7 * skill_ratio + 0.3 * experience_ratio, 4)
                candidates.append((score, resume, "matched_skills" if skill_ratio else "no_skill_evidence"))
            candidates.sort(key=lambda item: -item[0])
            for rank, (score, resume, reason) in enumerate(candidates, start=1):
                rows.append(
                    {
                        "position": job_id,
                        "candidate": as_text(pick(resume, "id", "code", default="")),
                        "score": score,
                        "rank": rank,
                        "reason": reason,
                        "human_confirm": human_confirm,
                    }
                )
                reasons.append(
                    {
                        "position": job_id,
                        "candidate": rows[-1]["candidate"],
                        "score": score,
                        "reason": reason,
                        "override_required": human_confirm,
                    }
                )
        fallback = {
            "summary": f"{len(rows)} ranked candidates; final interview decision stays human",
            "recommendations": ["never auto-reject candidates with insufficient information"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是招聘初筛助手，只给排序建议，不直接淘汰候选人。",
            user=to_json(rows),
            fallback=fallback,
        )
        return [
            ("shortlist.xlsx", to_csv(rows)),
            ("match-reasons.json", {"matches": reasons, "narrative": note}),
        ], tokens


class CompBandAnalysis(DomainHandler):
    name = "comp_band_analysis"
    us = ("US-358",)
    required = ("comp",)
    description = "薪酬带宽 P25/P50/P75、倒挂检测与 k-匿名抑制"

    async def run(self, inputs, ctx, step):
        comp = as_records(inputs.get("comp"))
        benchmark = as_records(inputs.get("benchmark"))
        regions = [as_text(r) for r in (inputs.get("regions") or [])]
        k_min = as_int(inputs.get("k_min") or ctx_param(ctx, "k_anonymity_min", 5), 5)
        benchmark_map = {
            (as_text(pick(b, "grade", default="")), as_text(pick(b, "region", default=""))): as_float(
                pick(b, "p50", "value", default=0.0)
            )
            for b in benchmark
        }
        groups: dict[tuple[str, str], list[float]] = defaultdict(list)
        for record in comp:
            grade = as_text(pick(record, "grade", default=""))
            region = as_text(pick(record, "region", default=""))
            if regions and region not in regions:
                continue
            groups[(grade, region)].append(as_float(pick(record, "salary", "comp", default=0.0)))
        rows = []
        suppressed = []
        for (grade, region), salaries in sorted(groups.items()):
            if len(salaries) < k_min:
                suppressed.append(
                    {"grade": grade, "region": region, "count": len(salaries), "reason": "k_anonymity"}
                )
                continue
            rows.append(
                {
                    "grade": grade,
                    "region": region,
                    "headcount": len(salaries),
                    "p25": round(percentile(salaries, 25), 2),
                    "p50": round(percentile(salaries, 50), 2),
                    "p75": round(percentile(salaries, 75), 2),
                    "market_p50": benchmark_map.get((grade, region)),
                    "band_width": round(percentile(salaries, 75) - percentile(salaries, 25), 2),
                    "individual_detail": False,
                }
            )
        inversions = []
        by_region: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            by_region[row["region"]].append(row)
        for region, grade_rows in by_region.items():
            ordered = sorted(grade_rows, key=lambda row: row["grade"])
            for lower, higher in zip(ordered, ordered[1:], strict=False):
                if lower["p50"] > higher["p50"]:
                    inversions.append(
                        {
                            "region": region,
                            "lower_grade": lower["grade"],
                            "higher_grade": higher["grade"],
                            "lower_p50": lower["p50"],
                            "higher_p50": higher["p50"],
                        }
                    )
        anomaly = {"suppressed": suppressed, "inversions": inversions}
        fallback = {
            "summary": f"{len(rows)} bands published, {len(suppressed)} suppressed below k={k_min}",
            "recommendations": ["never output individual salary details or names"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是薪酬分析师，样本少于 k 拒绝输出，倒挂只给人数与职级。",
            user=to_json(anomaly),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("comp-band.xlsx", to_csv(rows)), ("anomaly.json", anomaly)], tokens