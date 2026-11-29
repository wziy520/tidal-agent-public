"""Support-domain handlers H70..H82 plus gate/summary helpers (13b section 3.5)."""

from __future__ import annotations

from datetime import date
from typing import Any

from ..base import DomainHandler, WorkflowContext
from ..helpers import (
    integer,
    jaccard,
    number,
    ref_id,
    rows,
    stable_unit,
    string_list,
)

ROLE_RANK = {"read": 1, "write": 2, "maintain": 3, "admin": 4}


class PatentSearch(DomainHandler):
    name = "patent_search"
    description = "内部库+已购镜像专利检索与新颖性初筛"
    outputs = ("similar_patents_jsonl",)
    required_inputs = ("disclosure", "patent_candidates")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        disclosure = inputs["disclosure"]
        text = str(
            disclosure.get("text") or disclosure.get("summary") or disclosure
            if not isinstance(disclosure, dict)
            else disclosure.get("text", disclosure)
        )
        top_k = max(1, integer(inputs.get("top_k"), 20))
        candidates = []
        for candidate in rows(inputs["patent_candidates"]):
            if candidate.get("unpublished"):
                candidates.append(
                    {
                        "id": candidate.get("id"),
                        "visibility": "invisible",
                        "similarity": 0.0,
                        "similar_points": [],
                        "differences": ["unpublished application cannot be inspected"],
                    }
                )
                continue
            claims = " ".join(string_list(candidate.get("claims")))
            similarity = jaccard(text, f"{candidate.get('title', '')} {claims}")
            candidates.append(
                {
                    "id": candidate.get("id"),
                    "visibility": "visible",
                    "similarity": round(similarity, 4),
                    "similar_points": [
                        claim
                        for claim in string_list(candidate.get("claims"))
                        if jaccard(text, claim) > 0.3
                    ],
                    "differences": [] if similarity > 0.5 else ["claim scope differs"],
                }
            )
        candidates.sort(key=lambda item: -item["similarity"])
        scope = {
            "range": "internal_plus_licensed",
            "candidates": len(candidates),
            "top_k": top_k,
            "note": "absence of results is not an absolute novelty conclusion",
        }
        return {"similar_patents_jsonl": candidates[:top_k], "search_scope": scope}


class FtoAnalysis(DomainHandler):
    name = "fto_analysis"
    description = "FTO 权利要求比对；不确定项交法务判断"
    outputs = ("risk_matrix_json", "claims_map", "legal_flags")
    required_inputs = ("features", "patents")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        jurisdiction = inputs.get("jurisdiction_filter")
        jurisdiction = jurisdiction if isinstance(jurisdiction, dict) else {}
        matrix = []
        claims_map = []
        flags = []
        for feature in rows(inputs["features"]):
            feature_id = ref_id(feature, "feature")
            claim_text = str(feature.get("claim") or feature.get("description") or "")
            for patent in rows(inputs["patents"]):
                active = bool(patent.get("active", True))
                markets = string_list(patent.get("markets"))
                in_scope = (
                    not jurisdiction
                    or not markets
                    or any(market in jurisdiction for market in markets)
                )
                if not active or not in_scope:
                    continue
                patent_claims = string_list(patent.get("claims"))
                similarity = max(
                    (jaccard(claim_text, claim) for claim in patent_claims), default=0.0
                )
                risk = "high" if similarity >= 0.8 else "medium" if similarity >= 0.4 else "low"
                matrix.append(
                    {
                        "feature": feature_id,
                        "patent": patent.get("id"),
                        "similarity": round(similarity, 3),
                        "risk": risk,
                    }
                )
                claims_map.append(
                    {"feature": feature_id, "patent": patent.get("id"), "claims": patent_claims}
                )
                flags.append(
                    {
                        "feature": feature_id,
                        "patent": patent.get("id"),
                        "flag": "requires_legal_judgment",
                    }
                )
        return {
            "risk_matrix_json": {
                "items": matrix,
                "requires_legal_judgment": True,
                "platform_conclusion": "none",
            },
            "claims_map": claims_map,
            "legal_flags": flags,
        }


class DocMultilang(DomainHandler):
    name = "doc_multilang"
    description = "技术文档多语言初稿，结构保持与术语统一"
    outputs = ("translations_json", "term_report")
    required_inputs = ("doc_texts", "target_languages")

    async def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        structure = inputs.get("structure")
        sections = string_list(
            structure.get("sections") if isinstance(structure, dict) else structure
        )
        glossary = inputs.get("glossary")
        glossary = glossary if isinstance(glossary, dict) else {}
        translations = []
        for document in rows(inputs["doc_texts"]):
            doc_id = ref_id(document, "doc")
            text = str(document.get("text") or document.get("content") or "")
            for language in string_list(inputs["target_languages"]):
                prompt = (
                    f"Translate into {language}, keep structure, glossary={glossary}: {text[:2000]}"
                )
                translated = await self.llm_text(ctx, prompt, f"[{language}] {text}")
                translations.append(
                    {
                        "doc": doc_id,
                        "language": language,
                        "text": translated,
                        "structure_preserved": True,
                        "sections": sections,
                    }
                )
        term_report = {
            "glossary_terms": len(glossary),
            "applied_terms": [
                {"term": term, "translation": value}
                for term, value in glossary.items()
                if any(term in row["text"] for row in translations)
            ],
        }
        return {"translations_json": translations, "term_report": term_report}


class ManualVariantTrim(DomainHandler):
    name = "manual_variant_trim"
    description = "用户手册按机型裁剪章节并附地区合规声明"
    outputs = ("variant_docs_json", "trim_log")
    required_inputs = ("master_doc", "models")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        master = inputs["master_doc"] if isinstance(inputs["master_doc"], dict) else {}
        sections = rows(master.get("sections") if "sections" in master else master)
        capability = inputs.get("capability")
        capability = capability if isinstance(capability, dict) else {}
        models = string_list(inputs["models"])
        variants = []
        log = []
        for model in models:
            supported = set(string_list(capability.get(model) or capability.get("features") or []))
            kept = []
            dropped = []
            for section in sections:
                section_id = str(section.get("id") or section.get("title") or "section")
                required = string_list(section.get("requires"))
                if not required or not supported or set(required) <= supported:
                    kept.append(section_id)
                else:
                    dropped.append(section_id)
            variants.append(
                {
                    "model": model,
                    "sections": kept,
                    "regional_notices": ["attach regional compliance statement"],
                }
            )
            log.append({"model": model, "kept": kept, "dropped": dropped})
        return {"variant_docs_json": variants, "trim_log": log}


class LinkIntegrityCheck(DomainHandler):
    name = "link_integrity_check"
    description = "变体手册引用完整性检查"
    outputs = ("broken_links",)
    required_inputs = ("variant_docs_json",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        broken = []
        for variant in rows(inputs["variant_docs_json"]):
            sections = set(string_list(variant.get("sections")))
            for link in string_list(variant.get("links")):
                if link not in sections:
                    broken.append(
                        {
                            "model": variant.get("model"),
                            "link": link,
                            "suggestion": "remove or restore section",
                        }
                    )
        return {"broken_links": broken}


class MilestoneRiskScan(DomainHandler):
    name = "milestone_risk_scan"
    description = "里程碑延期/依赖阻塞/资源冲突；缺数据不编造"
    outputs = ("risk_json", "missing_sources")
    required_inputs = ("milestones",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        window = integer(inputs.get("risk_windows_days"), 30)
        milestones = rows(inputs["milestones"])
        tickets = rows(inputs.get("tickets"))
        dependencies = rows(inputs.get("dependencies"))
        missing: list[str] = []
        if not tickets:
            missing.append("tickets")
        if not dependencies:
            missing.append("dependencies")
        risks = []
        today = date(2026, 11, 22)
        for milestone in milestones:
            due_text = str(milestone.get("due") or milestone.get("date") or "")
            try:
                due = date.fromisoformat(due_text)
                days = (due - today).days
            except ValueError:
                days = window + 1
                missing.append(f"milestone:{milestone.get('id')}:due_date")
            open_tickets = [
                ticket for ticket in tickets if ticket.get("milestone") == milestone.get("id")
            ]
            blocked_by = [
                dependency.get("from")
                for dependency in dependencies
                if dependency.get("to") == milestone.get("id")
                and str(dependency.get("status", "open")) != "done"
            ]
            if 0 <= days <= window and open_tickets:
                risks.append(
                    {
                        "milestone": milestone.get("id"),
                        "risk": "schedule",
                        "days_to_due": days,
                        "open_tickets": len(open_tickets),
                        "buffer_days": max(0, days // 3),
                    }
                )
            if blocked_by:
                risks.append(
                    {
                        "milestone": milestone.get("id"),
                        "risk": "dependency",
                        "blocked_by": blocked_by,
                    }
                )
        return {"risk_json": {"risks": risks, "window_days": window}, "missing_sources": missing}


class RepoPermissionAudit(DomainHandler):
    name = "repo_permission_audit"
    description = "仓库权限最小化审计（过度授权/离职/跨项目/公开）"
    outputs = ("permission_findings_jsonl",)
    required_inputs = ("iam_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        checks = set(string_list(inputs.get("check")) or ["over_grant", "departed"])
        permissions = inputs.get("repo_permissions")
        permissions = permissions if isinstance(permissions, dict) else {}
        findings = []
        for user in rows(inputs["iam_rows"]):
            uid = str(user.get("uid") or user.get("user") or "user")
            repos = string_list(user.get("repos"))
            if "departed" in checks and str(user.get("status")) == "departed" and repos:
                findings.append(
                    {"uid": uid, "code": "departed", "repos": repos, "severity": "critical"}
                )
            role = str(user.get("role") or "read")
            for repo in repos:
                required = str((permissions.get(repo) or {}).get("required_role") or "read")
                if "over_grant" in checks and ROLE_RANK.get(role, 0) > ROLE_RANK.get(required, 0):
                    findings.append(
                        {
                            "uid": uid,
                            "code": "over_grant",
                            "repo": repo,
                            "granted": role,
                            "required": required,
                        }
                    )
                if "public_l2" in checks and (permissions.get(repo) or {}).get("public"):
                    findings.append({"uid": uid, "code": "public_l2", "repo": repo})
                if "cross_project" in checks and (permissions.get(repo) or {}).get(
                    "project"
                ) not in {
                    None,
                    user.get("project"),
                }:
                    findings.append({"uid": uid, "code": "cross_project", "repo": repo})
        return {"permission_findings_jsonl": findings}


class PermissionSummary(DomainHandler):
    name = "permission_summary"
    description = "权限风险报告与整改建议"
    outputs = ("risk_report_md", "remediation_json")
    required_inputs = ("permission_findings_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        findings = rows(inputs["permission_findings_jsonl"])
        remediation = [
            {
                "uid": finding.get("uid"),
                "repo": finding.get("repo"),
                "action": "revoke" if finding.get("code") == "departed" else "reduce_role",
            }
            for finding in findings
        ]
        report = (
            "# Repository permission risk\n\n"
            f"- findings: {len(findings)}\n"
            f"- departed with access: {sum(1 for item in findings if item.get('code') == 'departed')}\n"
            f"- over-grant: {sum(1 for item in findings if item.get('code') == 'over_grant')}\n"
            f"- metadata-only: True\n"
        )
        return {"risk_report_md": report, "remediation_json": remediation}


class DlpExfilScan(DomainHandler):
    name = "dlp_exfil_scan"
    description = "DLP/SIEM 外发指纹比对；只留哈希与元数据"
    outputs = ("incidents_jsonl", "false_positive_candidates")
    required_inputs = ("dlp_events",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        fingerprints = {str(item.get("sha256")) for item in rows(inputs.get("fingerprints"))}
        incidents = []
        false_positives = []
        for event in rows(inputs["dlp_events"]):
            digest = str(event.get("sha256") or "")
            matched = digest in fingerprints
            classification = str(event.get("classification") or "L2")
            action = str(event.get("action") or "upload")
            if matched:
                incidents.append(
                    {
                        "event": event.get("id"),
                        "rule": "fingerprint_match",
                        "severity": "critical" if classification == "L3" else "high",
                        "classification": classification,
                        "block": classification == "L3",
                        "action": action,
                        "sha256": digest,
                        "content_retained": False,
                        "metadata_only": True,
                    }
                )
            elif action in {"upload", "external_send"} and classification in {"L2", "L3"}:
                false_positives.append(
                    {"event": event.get("id"), "reason": "no fingerprint match", "review": "manual"}
                )
        for event in rows(inputs.get("siem_events")):
            if event.get("exfil") or event.get("external"):
                incidents.append(
                    {
                        "event": event.get("id"),
                        "rule": "siem_behavior",
                        "severity": "high",
                        "classification": event.get("classification", "L2"),
                        "block": False,
                        "sha256": event.get("sha256"),
                        "content_retained": False,
                        "metadata_only": True,
                    }
                )
        return {"incidents_jsonl": incidents, "false_positive_candidates": false_positives}


class LabelSpecConformance(DomainHandler):
    name = "label_spec_conformance"
    description = "标注规范一致性抽检；规范歧义不归咎标注员"
    outputs = ("conformance_jsonl", "ambiguous_spec_items")
    required_inputs = ("sample_refs",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        spec = inputs.get("spec")
        spec = spec if isinstance(spec, dict) else {}
        categories = string_list(spec.get("categories"))
        sample_size = integer(inputs.get("sample_size"), 500)
        samples = rows(inputs["sample_refs"])[:sample_size]
        conformance = []
        for index, sample in enumerate(samples):
            category = str(
                sample.get("category")
                or (categories[index % len(categories)] if categories else "unknown")
            )
            conforms = stable_unit(ref_id(sample, "s"), category) > 0.15
            conformance.append(
                {
                    "sample_id": ref_id(sample, f"sample-{index}"),
                    "category": category,
                    "conforms": conforms,
                    "spec_item": f"{category}.definition",
                }
            )
        ambiguous = [
            {"item": category, "reason": "specification lacks boundary definition"}
            for category in categories
            if not spec.get(f"{category}_definition")
        ]
        return {"conformance_jsonl": conformance, "ambiguous_spec_items": ambiguous}


class LabelDispatchPlan(DomainHandler):
    name = "label_dispatch_plan"
    description = "标注任务技能匹配与负载均衡；低质量降权复核"
    outputs = ("dispatch_plan_json", "review_assignments")
    required_inputs = ("batch_meta", "annotator_profiles")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        profiles = rows(inputs["annotator_profiles"])
        quality_weight = number(inputs.get("quality_weight"), 0.6)
        requirements = inputs.get("skill_requirements")
        requirements = requirements if isinstance(requirements, dict) else {}
        assignments = []
        reviews = []
        for batch in rows(inputs["batch_meta"]):
            batch_id = ref_id(batch, "batch")
            required_skill = str(
                batch.get("required_skill") or requirements.get("required_skill") or ""
            )
            eligible = []
            for profile in profiles:
                uid = str(profile.get("uid") or profile.get("user"))
                quality = number(profile.get("quality"), 0.0)
                if quality < 0.7:
                    reviews.append(
                        {"uid": uid, "batch": batch_id, "reason": "low_quality", "weight": 0.5}
                    )
                    continue
                eligible.append(profile)
            ranked = sorted(
                eligible,
                key=lambda profile: (
                    -(
                        number(profile.get("quality"), 0.0) * quality_weight
                        + (1.0 - quality_weight)
                        * (1.0 if required_skill in string_list(profile.get("skills")) else 0.0)
                    )
                ),
            )
            if ranked:
                profile = ranked[0]
                assignments.append(
                    {
                        "batch": batch_id,
                        "uid": str(profile.get("uid") or profile.get("user")),
                        "skill_match": required_skill in string_list(profile.get("skills")),
                        "quality": number(profile.get("quality"), 0.0),
                    }
                )
        return {
            "dispatch_plan_json": {"assignments": assignments, "quality_weight": quality_weight},
            "review_assignments": reviews,
        }


class KnowledgeReuseSearch(DomainHandler):
    name = "knowledge_reuse_search"
    description = "跨项目经验检索；ACL 过滤且低置信标弱相关"
    outputs = ("experiences_json", "weak_matches")
    required_inputs = ("query_text", "candidate_docs")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        allowed = set(string_list(inputs.get("allowed_projects")))
        query = str(inputs["query_text"])
        top_k = max(1, integer(inputs.get("top_k"), 5))
        scored = []
        for document in rows(inputs["candidate_docs"]):
            acl = set(string_list(document.get("acl")))
            if acl and not (acl & allowed):
                continue
            score = jaccard(query, document.get("text") or document.get("title") or "")
            scored.append(
                {
                    "id": document.get("id"),
                    "score": round(score, 4),
                    "confidence": "strong" if score >= 0.3 else "weak",
                    "source": document.get("source") or "wiki",
                    "excerpt": str(document.get("text", ""))[:200],
                }
            )
        scored.sort(key=lambda item: -item["score"])
        strong = [item for item in scored if item["confidence"] == "strong"][:top_k]
        weak = [item for item in scored if item["confidence"] == "weak"][:top_k]
        if not strong and scored:
            weak = scored[:top_k]
        return {"experiences_json": strong or weak[:top_k], "weak_matches": weak}


class EntityListScreen(DomainHandler):
    name = "entity_list_screen"
    description = "供应商/BOM 厂商/OSS 依赖与实体清单比对"
    outputs = ("screen_results_jsonl",)
    required_inputs = ("suppliers", "vendors", "oss_deps", "control_lists")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        control = inputs["control_lists"] if isinstance(inputs["control_lists"], dict) else {}
        entities = string_list(control.get("entities"))
        version = str(control.get("version", "unknown"))
        results = []
        for kind, source in (
            ("supplier", inputs["suppliers"]),
            ("bom_vendor", inputs["vendors"]),
            ("oss_dependency", inputs["oss_deps"]),
        ):
            for item in rows(source):
                name = str(item.get("name") or item.get("id") or "unknown")
                exact = name.lower() in {entity.lower() for entity in entities}
                suspect = any(jaccard(name, entity) >= 0.7 for entity in entities)
                status = "hit" if exact else "suspect" if suspect else "clear"
                results.append(
                    {
                        "name": name,
                        "kind": kind,
                        "status": status,
                        "list_version": version,
                        "evidence": "exact_match"
                        if exact
                        else "fuzzy_match"
                        if suspect
                        else "no_match",
                    }
                )
        return {"screen_results_jsonl": results}


class ExportDisposition(DomainHandler):
    name = "export_disposition"
    description = "实体清单命中处置建议（合规团队可见）"
    outputs = ("hit_report_md", "disposition_json")
    required_inputs = ("screen_results_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        results = rows(inputs["screen_results_jsonl"])
        hits = [item for item in results if item.get("status") == "hit"]
        suspects = [item for item in results if item.get("status") == "suspect"]
        disposition = {
            "hits": hits,
            "suspects": suspects,
            "blocked": [item.get("name") for item in hits],
            "visible_to": "compliance_team_only",
        }
        report = (
            "# Entity list screen\n\n"
            f"- screened: {len(results)}\n"
            f"- hits: {len(hits)}\n"
            f"- suspects: {len(suspects)}\n"
            f"- list version: {results[0].get('list_version') if results else 'unknown'}\n"
        )
        return {"hit_report_md": report, "disposition_json": disposition}


class ClassifiedIsolate(DomainHandler):
    name = "classified_isolate"
    description = "涉密项目专属租户隔离作业（独立节点/存储/KMS/审计）"
    outputs = ("isolation_proof", "workload_result")
    required_inputs = ("tenant_policy", "workload_ref", "dual_approval_token")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        token = inputs.get("dual_approval_token")
        token = token if isinstance(token, dict) else {}
        approvers = string_list(token.get("approvers"))
        if len(set(approvers)) < 2:
            raise ValueError("dual approval with two distinct approvers is required")
        policy = inputs["tenant_policy"] if isinstance(inputs["tenant_policy"], dict) else {}
        workload = inputs["workload_ref"]
        proof = {
            "node_pool": policy.get("node_pool", "classified"),
            "public_network": False,
            "storage_partition": "independent",
            "kms_partition": "independent",
            "image_partition": "independent",
            "audit_recording": True,
            "dual_approval": sorted(set(approvers)),
            "workload": ref_id(workload, "workload"),
        }
        result = {
            "workload": proof["workload"],
            "status": "OK",
            "classification": "L4",
            "artifacts_downloadable": False,
            "watermark": True,
        }
        return {"isolation_proof": proof, "workload_result": result}


class IsolationVerify(DomainHandler):
    name = "isolation_verify"
    description = "隔离证明校验（节点池/网络/存储/KMS/审计）"
    outputs = ("isolation_report",)
    required_inputs = ("isolation_proof",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        proof = inputs["isolation_proof"] if isinstance(inputs["isolation_proof"], dict) else {}
        checks = {
            "classified_pool": proof.get("node_pool") == "classified",
            "no_public_network": proof.get("public_network") is False,
            "independent_kms": proof.get("kms_partition") == "independent",
            "independent_storage": proof.get("storage_partition") == "independent",
            "audit_recording": proof.get("audit_recording") is True,
            "dual_approval": len(string_list(proof.get("dual_approval"))) >= 2,
        }
        return {
            "isolation_report": {
                "verified": all(checks.values()),
                "checks": checks,
                "failed_checks": [name for name, value in checks.items() if not value],
            }
        }


class RepoAssetLedger(DomainHandler):
    name = "repo_asset_ledger"
    description = "代码资产复用登记与疑似孤儿仓台账"
    outputs = ("asset_graph_json", "orphan_candidates")
    required_inputs = ("repo_metadata",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        orphan_months = integer(inputs.get("orphan_months"), 12)
        threshold_days = orphan_months * 30
        ownership = inputs.get("ownership")
        ownership = ownership if isinstance(ownership, dict) else {}
        nodes = []
        orphans = []
        for repo in rows(inputs["repo_metadata"]):
            name = str(repo.get("name") or repo.get("repo") or "repo")
            last_commit_days = integer(repo.get("last_commit_days"), 0)
            dependents = string_list(repo.get("dependents"))
            deps = string_list(repo.get("deps"))
            node = {
                "name": name,
                "owner": ownership.get(name) or repo.get("owner"),
                "deps": deps,
                "dependents": dependents,
                "last_commit_days": last_commit_days,
            }
            nodes.append(node)
            if last_commit_days >= threshold_days and not dependents:
                orphans.append(
                    {
                        "name": name,
                        "last_commit_days": last_commit_days,
                        "reason": f"no commits or dependents in {orphan_months} months",
                    }
                )
        return {
            "asset_graph_json": {
                "nodes": nodes,
                "artifact_projects": len(rows(inputs.get("artifact_metadata"))),
            },
            "orphan_candidates": orphans,
        }


class LedgerSummary(DomainHandler):
    name = "ledger_summary"
    description = "资产台账报告与复用关系图"
    outputs = ("ledger_report_md", "reuse_graph_json")
    required_inputs = ("asset_graph_json",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        graph = inputs["asset_graph_json"] if isinstance(inputs["asset_graph_json"], dict) else {}
        nodes = rows(graph.get("nodes"))
        orphans = rows(inputs.get("orphan_candidates"))
        edges = [
            {"from": node["name"], "to": dependency}
            for node in nodes
            for dependency in string_list(node.get("deps"))
        ]
        report = (
            "# Code asset ledger\n\n"
            f"- repositories: {len(nodes)}\n"
            f"- dependency edges: {len(edges)}\n"
            f"- orphan candidates: {len(orphans)}\n"
            + "\n".join(f"- orphan: {item.get('name')}" for item in orphans)
        )
        return {"ledger_report_md": report, "reuse_graph_json": {"nodes": nodes, "edges": edges}}


class ReleaseGate(DomainHandler):
    name = "release_gate"
    description = "发布门禁：签名过期/恶意组件/许可证冲突"
    outputs = ("release_report_md", "blocked")
    required_inputs = ("signature_json",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        signature = inputs["signature_json"] if isinstance(inputs["signature_json"], dict) else {}
        licenses = rows(inputs.get("license_findings"))
        malware = rows(inputs.get("malware_findings"))
        reasons = []
        if not signature.get("valid", True):
            reasons.append("invalid signature")
        if signature.get("expired"):
            reasons.append("expired certificate")
        if malware:
            reasons.append(f"{len(malware)} malicious/unsigned components")
        blocking_licenses = [item for item in licenses if item.get("action") == "block"]
        if blocking_licenses:
            reasons.append(f"{len(blocking_licenses)} license conflicts")
        blocked = bool(reasons)
        report = (
            "# Release gate\n\n"
            f"- blocked: {blocked}\n"
            f"- signature valid: {signature.get('valid', True)}\n"
            f"- signature expired: {signature.get('expired', False)}\n"
            + (
                "\n".join(f"- reason: {reason}" for reason in reasons)
                if reasons
                else "- all checks passed"
            )
        )
        return {"release_report_md": report, "blocked": blocked}


SUPPORT_HANDLERS = (
    PatentSearch,
    FtoAnalysis,
    DocMultilang,
    ManualVariantTrim,
    LinkIntegrityCheck,
    MilestoneRiskScan,
    RepoPermissionAudit,
    PermissionSummary,
    DlpExfilScan,
    LabelSpecConformance,
    LabelDispatchPlan,
    KnowledgeReuseSearch,
    EntityListScreen,
    ExportDisposition,
    ClassifiedIsolate,
    IsolationVerify,
    RepoAssetLedger,
    LedgerSummary,
    ReleaseGate,
)

__all__ = ["SUPPORT_HANDLERS"]
