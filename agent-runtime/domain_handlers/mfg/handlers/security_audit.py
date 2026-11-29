"""Export-control, security, audit and knowledge handlers (US-360..369)."""

from __future__ import annotations

import hashlib
import json
import os
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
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

# Versioned fallback control lists.  Production overrides them with a signed
# data pack (TIDAL_EXPORT_CONTROL_LISTS points at a JSON file) so that ECCN
# hints and sanctioned countries track regulation changes.
DEFAULT_CONTROL_LISTS: dict[str, Any] = {
    "version": "2026-11",
    "effective_at": "2026-11-01",
    "sanctioned_countries": ["IR", "KP", "SY", "CU", "RU"],
    "controlled_data_types": [
        "technical",
        "design",
        "source_code",
        "encryption",
        "controlled",
    ],
    "eccn_hints": {
        "crypto": "5A002",
        "encryption": "5A002",
        "sensor": "6A003",
        "laser": "6A005",
        "software": "3D001",
        "technology": "3E001",
        "semiconductor": "3B001",
        "radio": "5A001",
    },
}


def load_control_lists(path: str | Path | None = None) -> dict[str, Any]:
    """Load a versioned control-list pack, falling back to the built-in one."""

    location = path or os.environ.get("TIDAL_EXPORT_CONTROL_LISTS", "")
    if not location:
        return dict(DEFAULT_CONTROL_LISTS)
    try:
        payload = json.loads(Path(location).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"export control list pack is unreadable: {exc}") from exc
    if not isinstance(payload, dict):
        raise ValueError("export control list pack must be an object")
    merged = {**DEFAULT_CONTROL_LISTS, **payload}
    if not isinstance(merged.get("sanctioned_countries"), list):
        raise ValueError("sanctioned_countries must be a list")
    if not isinstance(merged.get("eccn_hints"), dict):
        raise ValueError("eccn_hints must be an object")
    return merged


class ExportControlReview(DomainHandler):
    name = "export_control_review"
    us = ("US-360", "US-361")
    required = ("mode",)
    description = "物项 ECCN/制裁名单分类与视同出口三态判定（命中即阻断）"

    def __init__(self, control_lists: dict[str, Any] | None = None) -> None:
        lists = control_lists or load_control_lists()
        self._lists = lists
        self._version = as_text(lists.get("version", "unknown"))
        self._effective = as_text(lists.get("effective_at", ""))
        self._sanctioned = {as_text(item).upper() for item in lists["sanctioned_countries"]}
        self._controlled = {as_text(item).lower() for item in lists["controlled_data_types"]}
        self._eccn = {as_text(key).lower(): as_text(value) for key, value in lists["eccn_hints"].items()}

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "classify"))
        if mode == "deemed":
            return await self._deemed(inputs, ctx, step)
        return await self._classify(inputs, ctx, step)

    async def _classify(self, inputs, ctx, step):
        items = as_records(inputs.get("items"))
        countries = {as_text(c).upper() for c in (inputs.get("countries") or [])}
        parties = as_records(inputs.get("end_user"))
        block_on_hit = bool(ctx_param(ctx, "block_on_hit", True))
        sanctioned_party = any(bool(pick(party, "sanctioned", "hit", default=False)) for party in parties)
        rows = []
        for item in items:
            text = to_json(item).lower()
            eccn = next((code for keyword, code in self._eccn.items() if keyword in text), "EAR99")
            item_countries = {as_text(c).upper() for c in (pick(item, "countries", default=[]) or [])} or countries
            country_hit = bool(item_countries & self._sanctioned)
            hit = sanctioned_party or country_hit
            if hit and block_on_hit:
                state = "blocked"
            elif eccn != "EAR99" or hit:
                state = "license_required"
            else:
                state = "accessible"
            rows.append(
                {
                    "item": as_text(pick(item, "id", "item_id", default="")),
                    "eccn_candidate": eccn,
                    "countries": ";".join(sorted(item_countries)),
                    "sanctions_hit": hit,
                    "state": state,
                    "evidence": as_text(pick(item, "description", "category", default="")),
                    "expert_review": eccn == "EAR99" and bool(pick(item, "ambiguous", default=False)),
                    "control_list_version": self._version,
                    "control_list_effective_at": self._effective,
                }
            )
        fallback = {
            "summary": f"{sum(1 for r in rows if r['state'] == 'blocked')} blocked, {sum(1 for r in rows if r['state'] == 'license_required')} license-required (control list {self._version})",
            "recommendations": ["sanctions hits block immediately; technical expert decides ambiguous ECCN"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是出口管制分类专家，命中制裁名单立即阻断并告警。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("ec-screening.xlsx", to_csv(rows))], tokens

    async def _deemed(self, inputs, ctx, step):
        positions = as_records(inputs.get("positions"))
        data_types = {as_text(d).lower() for d in (inputs.get("data_types") or [])}
        countries = [as_text(c).upper() for c in (ctx_param(ctx, "countries", []) or [])]
        rule = as_text(inputs.get("rule", ""))
        controlled = bool(data_types & self._controlled)
        rows = []
        for country in countries or ["unknown"]:
            for position in positions:
                position_name = as_text(pick(position, "role", "position", "id", default=""))
                access = as_text(pick(position, "access", "systems", default="")).lower()
                if country in self._sanctioned:
                    state = "prohibited"
                elif controlled or "design" in access or "source" in access:
                    state = "license_required"
                else:
                    state = "accessible"
                rows.append(
                    {
                        "country": country,
                        "position": position_name,
                        "access": access,
                        "data_types": ";".join(sorted(data_types)),
                        "state": state,
                        "rule": rule,
                        "reversible_deidentification": bool(pick(position, "reversible", default=False)),
                        "control_list_version": self._version,
                        "control_list_effective_at": self._effective,
                    }
                )
        fallback = {
            "summary": f"{len(rows)} deemed-export combinations assessed (control list {self._version})",
            "recommendations": ["reversible de-identification does not make access permissible"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是视同出口合规专家，可访问/需许可/禁止三态并给出依据。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown(
            "视同出口判定",
            {
                "摘要": note.get("summary", ""),
                "适用规则": rule or "default",
                "管制清单版本": self._version,
                "生效日期": self._effective,
                "组合": rows,
            },
        )
        return [("deemed-export.md", md)], tokens


class PermissionAudit(DomainHandler):
    name = "permission_audit"
    us = ("US-363",)
    required = ("policies",)
    description = "过度授权/长期未用/离职未回收与未分类机密资产审计"

    async def run(self, inputs, ctx, step):
        policies = as_records(inputs.get("policies"))
        assets = as_records(inputs.get("assets"))
        labels = as_records(inputs.get("labels"))
        labeled_assets = {
            as_text(pick(label, "asset", "id", default="")): as_text(pick(label, "label", default=""))
            for label in labels
        }
        rows = []
        for policy in policies:
            role = as_text(pick(policy, "role", default="")).lower()
            last_used = as_int(pick(policy, "last_used_days", default=0), 0)
            active = bool(pick(policy, "active", default=True))
            overprivileged = role in {"admin", "owner", "root"} and not bool(pick(policy, "justified", default=False))
            unused = last_used > 90
            orphan = not active
            if overprivileged or unused or orphan:
                rows.append(
                    {
                        "system": as_text(pick(policy, "system", default="")),
                        "principal": as_text(pick(policy, "principal", "user", default="")),
                        "role": role,
                        "last_used_days": last_used,
                        "overprivileged": overprivileged,
                        "unused_90d": unused,
                        "orphan": orphan,
                        "action": "revoke_ticket_draft",
                    }
                )
        for asset in assets:
            asset_id = as_text(pick(asset, "id", "asset", default=""))
            label = labeled_assets.get(asset_id, "")
            if not label and bool(pick(asset, "confidential", default=True)):
                rows.append(
                    {
                        "system": as_text(pick(asset, "system", default="")),
                        "principal": asset_id,
                        "role": "asset",
                        "last_used_days": 0,
                        "overprivileged": False,
                        "unused_90d": False,
                        "orphan": False,
                        "action": "classify_asset",
                        "unlabeled_confidential": True,
                    }
                )
        fallback = {
            "summary": f"{len(rows)} permission/asset findings; revocation only creates ticket drafts",
            "recommendations": ["no automatic permission revocation"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 IAM 审计专家，回收权限仅生成工单草稿。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("permission-audit.xlsx", to_csv(rows))], tokens


class PmoReporting(DomainHandler):
    name = "pmo_reporting"
    us = ("US-364", "US-365")
    required = ("mode",)
    description = "车型项目里程碑风险扫描与周报/Gate 材料汇总"

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "risk"))
        if mode == "weekly":
            return await self._weekly(inputs, ctx, step)
        return await self._risk(inputs, ctx, step)

    async def _risk(self, inputs, ctx, step):
        projects = as_records(inputs.get("projects"))
        dependencies = as_records(inputs.get("deps"))
        top_n = as_int(inputs.get("top_n") or 20, 20)
        today = date(2026, 11, 22)
        dep_map: dict[str, list[str]] = defaultdict(list)
        for dep in dependencies:
            dep_map[as_text(pick(dep, "from", default=""))].append(as_text(pick(dep, "to", default="")))
        rows = []
        for project in projects:
            planned = as_text(pick(project, "planned", "planned_date", default=""))
            actual = as_text(pick(project, "actual", "actual_date", default=""))
            delay = as_int(pick(project, "delay_days", default=0), 0)
            if not delay and planned:
                try:
                    planned_date = date.fromisoformat(planned[:10])
                    actual_date = date.fromisoformat(actual[:10]) if actual else today
                    delay = (actual_date - planned_date).days
                except ValueError:
                    delay = 0
            blocked_by = dep_map.get(as_text(pick(project, "id", default="")), [])
            critical = delay > 5 or bool(pick(project, "critical_path", default=False)) and delay > 0
            rows.append(
                {
                    "project": as_text(pick(project, "id", "name", default="")),
                    "gate": as_text(pick(project, "gate", default="")),
                    "planned": planned,
                    "actual": actual,
                    "delay_days": delay,
                    "blocked_by": ";".join(blocked_by),
                    "overdue": delay > 0,
                    "high_risk": critical,
                    "recovery": "add_resources" if critical else "monitor",
                }
            )
        rows.sort(key=lambda row: (-row["delay_days"], row["project"]))
        rows = rows[:top_n]
        fallback = {
            "summary": f"{sum(1 for r in rows if r['high_risk'])} high-risk projects; critical delay >5 days",
            "recommendations": ["cross-BU view must remain aggregated"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 PMO 项目风险经理，关键路径延迟>5 天标高危。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("program-risk.xlsx", to_csv(rows))], tokens

    async def _weekly(self, inputs, ctx, step):
        weekly = as_records(inputs.get("weekly"))
        qms = as_records(inputs.get("qms"))
        plm = as_records(inputs.get("plm"))
        bu = as_text(inputs.get("bu", ""))
        period = as_text(inputs.get("period", ""))
        rows = []
        for report in weekly:
            project = as_text(pick(report, "project", default=""))
            issues = sum(
                as_int(pick(item, "issues", "count", default=0), 0)
                for item in qms
                if as_text(pick(item, "project", default="")) == project
            )
            deliverables = sum(
                as_int(pick(item, "deliverables", default=0), 0)
                for item in plm
                if as_text(pick(item, "project", default="")) == project
            )
            rows.append(
                {
                    "project": project,
                    "progress": as_float(pick(report, "progress", default=0.0)),
                    "quality": as_float(pick(report, "quality", default=0.0)),
                    "cost": as_float(pick(report, "cost", default=0.0)),
                    "issues": issues,
                    "deliverables": deliverables,
                    "risk": "high" if issues > 1 else ("medium" if issues else "low"),
                }
            )
        pages = {
            "进度": [{"project": r["project"], "progress": r["progress"]} for r in rows],
            "质量": [{"project": r["project"], "quality": r["quality"], "issues": r["issues"]} for r in rows],
            "成本": [{"project": r["project"], "cost": r["cost"]} for r in rows],
            "风险": [{"project": r["project"], "risk": r["risk"]} for r in rows],
        }
        fallback = {
            "summary": f"weekly report for BU {bu}, period {period}",
            "recommendations": ["project manager confirmation required before submission"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 PMO 报告专员，统一集团口径重算并标差异。",
            user=to_json(pages),
            fallback=fallback,
        )
        gate_pack = to_markdown(
            "项目周报与 Gate 材料",
            {"摘要": note.get("summary", ""), "BU": bu, "周期": period, **pages},
        )
        return [("weekly-report.pptx", gate_pack), ("gate-pack.md", gate_pack)], tokens


class AuditSampling(DomainHandler):
    name = "audit_sampling"
    us = ("US-367",)
    required = ("packages",)
    description = "招投标确定性抽样、围标/串标与关联方线索（线索非结论）"

    async def run(self, inputs, ctx, step):
        packages = as_records(inputs.get("packages"))
        tenders = as_records(inputs.get("tenders"))
        registry = as_records(inputs.get("registry"))
        rate = as_float(inputs.get("rate") or ctx_param(ctx, "sample_rate", 0.1), 0.1)
        threshold = int(rate * 10000)
        tender_by_package: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for tender in tenders:
            tender_by_package[as_text(pick(tender, "package", default=""))].append(tender)
        registry_by_company = {
            as_text(pick(record, "company", "name", default="")): record for record in registry
        }
        rows = []
        for package in packages:
            package_id = as_text(pick(package, "id", default=""))
            digest = int(hashlib.sha256(package_id.encode()).hexdigest()[:8], 16) % 10000
            sampled = digest < threshold
            bids = tender_by_package.get(package_id, [])
            prices = [as_float(pick(bid, "price", default=0.0)) for bid in bids if as_float(pick(bid, "price", default=0.0))]
            price_spread = (max(prices) - min(prices)) / mean(prices) if prices and mean(prices) else 0.0
            companies = [as_text(pick(bid, "supplier", default="")) for bid in bids]
            related = []
            for company in companies:
                record = registry_by_company.get(company, {})
                shareholders = {as_text(s) for s in (pick(record, "shareholders", default=[]) or [])}
                people = {as_text(p) for p in (pick(record, "people", default=[]) or [])}
                if shareholders & set(companies) - {company}:
                    related.append(company)
                if people and any(people & {as_text(p) for p in (pick(registry_by_company.get(other, {}), "people", default=[]) or [])} for other in companies if other != company):
                    related.append(company)
            collusion = len(companies) >= 2 and price_spread < 0.01
            rows.append(
                {
                    "package": package_id,
                    "sampled": sampled,
                    "bidders": len(companies),
                    "price_spread": round(price_spread, 4),
                    "collusion_suspicion": collusion,
                    "related_parties": ";".join(sorted(set(related))),
                    "risk": "high" if related else ("medium" if collusion else "low"),
                    "conclusion": "lead_only_requires_auditor_verification",
                }
            )
        fallback = {
            "summary": f"{sum(1 for r in rows if r['sampled'])} sampled packages, {sum(1 for r in rows if r['risk'] == 'high')} high-risk leads",
            "recommendations": ["leads are not conclusions; auditor verification required"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是内审数据分析师，线索不是结论需审计师核实。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("audit-leads.xlsx", to_csv(rows))], tokens


class ExpenseAnomaly(DomainHandler):
    name = "expense_anomaly"
    us = ("US-368",)
    required = ("expenses",)
    description = "费用报销三单匹配、重复发票/超标/拆分与工号化展示"

    async def run(self, inputs, ctx, step):
        expenses = as_records(inputs.get("expenses"))
        invoices = as_records(inputs.get("invoices"))
        approvals = as_records(inputs.get("approvals"))
        period = as_text(inputs.get("period", ""))
        pseudonymize = bool(ctx_param(ctx, "pseudonymize_employee", True))
        invoice_by_id = {as_text(pick(inv, "id", default="")): inv for inv in invoices}
        approval_by_expense = {
            as_text(pick(app, "id", "expense", default="")): as_text(pick(app, "status", default="pending"))
            for app in approvals
        }
        invoice_counts = Counter(as_text(pick(exp, "invoice", "invoice_id", default="")) for exp in expenses)
        employee_totals: dict[tuple[str, str], float] = defaultdict(float)
        for expense in expenses:
            employee_totals[
                (as_text(pick(expense, "employee", default="")), as_text(pick(expense, "date", default="")))
            ] += as_float(pick(expense, "amount", default=0.0))
        rows = []
        for expense in expenses:
            expense_id = as_text(pick(expense, "id", default=""))
            invoice_id = as_text(pick(expense, "invoice", "invoice_id", default=""))
            amount = as_float(pick(expense, "amount", default=0.0))
            employee = as_text(pick(expense, "employee", default=""))
            employee_display = (
                hashlib.sha256(employee.encode()).hexdigest()[:8] if pseudonymize else employee
            )
            anomalies = []
            if invoice_counts.get(invoice_id, 0) > 1:
                anomalies.append("duplicate_invoice")
            if amount > 5000:
                anomalies.append("over_limit")
            if employee_totals[(employee, as_text(pick(expense, "date", default="")))] > 5000:
                anomalies.append("split_purchase")
            if invoice_id not in invoice_by_id:
                anomalies.append("missing_invoice")
            if approval_by_expense.get(expense_id, "pending") != "approved":
                anomalies.append("missing_approval")
            if not anomalies:
                continue
            invoice = invoice_by_id.get(invoice_id, {})
            rows.append(
                {
                    "expense": expense_id,
                    "employee": employee_display,
                    "period": period,
                    "amount": amount,
                    "invoice": invoice_id,
                    "invoice_amount": as_float(pick(invoice, "amount", default=0.0)),
                    "anomalies": ";".join(anomalies),
                    "evidence_missing": "missing_invoice" in anomalies,
                }
            )
        fallback = {
            "summary": f"{len(rows)} expense anomalies; pseudonymized for audit group",
            "recommendations": ["audit group only; no automatic reimbursement action"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是内审费用分析专家，重复发票/超标/拆分三类，工号化展示。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("expense-anomaly.xlsx", to_csv(rows))], tokens


class StandardTerminologyCheck(DomainHandler):
    name = "standard_terminology_check"
    us = ("US-369",)
    required = ("standards", "glossary")
    description = "标准/术语同义异名、一名多义、版本冲突与重复案例"

    async def run(self, inputs, ctx, step):
        standards = as_records(inputs.get("standards"))
        glossary_raw = inputs.get("glossary")
        glossary = as_dict(glossary_raw)
        terms = as_records(glossary.get("terms")) if glossary.get("terms") else as_records(glossary_raw)
        threshold = as_float(inputs.get("threshold") or ctx_param(ctx, "duplicate_threshold", 0.85), 0.85)
        rows = []
        by_term: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for term in terms:
            by_term[as_text(pick(term, "term", default=""))].append(term)
        for term, entries in by_term.items():
            definitions = {as_text(pick(entry, "definition", default="")) for entry in entries} - {""}
            if len(definitions) > 1:
                rows.append(
                    {
                        "term": term,
                        "issue": "polysemy",
                        "detail": "multiple definitions",
                        "count": len(definitions),
                        "source": ";".join(as_text(pick(entry, "source", default="")) for entry in entries),
                    }
                )
        term_names = [name for name in by_term if name]
        for index, left in enumerate(term_names):
            for right in term_names[index + 1 :]:
                left_entries = by_term[left]
                right_entries = by_term[right]
                left_defs = [as_text(pick(entry, "definition", default="")) for entry in left_entries]
                right_defs = [as_text(pick(entry, "definition", default="")) for entry in right_entries]
                matched = any(
                    first and second and jaccard(first, second) >= threshold
                    for first in left_defs
                    for second in right_defs
                )
                if matched:
                    rows.append(
                        {
                            "term": f"{left}|{right}",
                            "issue": "synonym",
                            "detail": "near-identical definitions",
                            "count": 2,
                            "source": "glossary",
                        }
                    )
        version_map: dict[str, set[str]] = defaultdict(set)
        for entry in terms + standards:
            identifier = as_text(pick(entry, "id", "standard", default=""))
            version = as_text(pick(entry, "version", default=""))
            if identifier and version:
                version_map[identifier].add(version)
        for identifier, versions in version_map.items():
            if len(versions) > 1:
                rows.append(
                    {
                        "term": identifier,
                        "issue": "version_conflict",
                        "detail": ";".join(sorted(versions)),
                        "count": len(versions),
                        "source": "standards",
                    }
                )
        duplicates = []
        for index, left in enumerate(standards):
            for right in standards[index + 1 :]:
                similarity = jaccard(left, right)
                if similarity >= threshold:
                    duplicates.append(
                        {
                            "left": as_text(pick(left, "id", default="")),
                            "right": as_text(pick(right, "id", default="")),
                            "similarity": similarity,
                        }
                    )
        fallback = {
            "summary": f"{len(rows)} terminology issues, {len(duplicates)} duplicate standard pairs",
            "recommendations": ["propose a merge, never merge automatically"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是标准化与知识管理专家，跨部经验附来源与适用范围。",
            user=to_json({"issues": rows, "duplicates": duplicates}),
            fallback=fallback,
        )
        md = to_markdown(
            "重复/经验案例",
            {"摘要": note.get("summary", ""), "重复标准": duplicates or ["none"]},
        )
        return [("terminology-issues.xlsx", to_csv(rows)), ("duplicate-cases.md", md)], tokens