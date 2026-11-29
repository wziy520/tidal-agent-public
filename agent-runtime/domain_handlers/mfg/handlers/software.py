"""Embedded / vehicle software domain handlers (US-301..304, US-314)."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, ClassVar

from domain_handlers.mfg.support import (
    DomainHandler,
    as_dict,
    as_int,
    as_records,
    as_text,
    cluster_records,
    ctx_param,
    fan_out_values,
    maybe_tool,
    narrative,
    normalize_log,
    pick,
    redact_text,
    to_csv,
    to_json,
    to_markdown,
)

SEVERITY_ORDER = {"blocker": 0, "critical": 1, "major": 2, "minor": 3}


def _severity(record: dict[str, Any]) -> str:
    value = as_text(pick(record, "severity", "level", default="major")).lower()
    return value if value in SEVERITY_ORDER else "major"


class MisraCheckPatch(DomainHandler):
    name = "misra_check_patch"
    us = ("US-301",)
    required = ("workdir",)
    description = "MISRA/CERT/内部规范分级检查，生成补测覆盖与 patch（不推送）"

    async def run(self, inputs, ctx, step):
        workdir = as_dict(inputs["workdir"])
        branches = fan_out_values(inputs, ctx, "branches") or as_dict(workdir).get("branches")
        branches = [as_text(b) for b in (branches or ["default"])]
        findings = as_records(workdir.get("findings")) or as_records(inputs.get("findings"))
        if not findings:
            files = [as_text(f) for f in workdir.get("files", [])] or ["unknown"]
            findings = [
                {
                    "rule": "MISRA-C-2012-10.1",
                    "severity": "major",
                    "file": files[0],
                    "line": 1,
                    "message": "no lint output supplied; manual review required",
                    "fix": "",
                }
            ]
        rules = [as_text(r) for r in (inputs.get("rules") or ["misra_c2012"])]
        tool_findings = await maybe_tool(
            ctx,
            "ci",
            "misra_lint",
            {"image": inputs.get("image", ""), "rules": rules, "workdir": workdir},
        )
        if tool_findings:
            findings = tool_findings + findings
        for finding in findings:
            finding["severity"] = _severity(finding)
        counts = Counter(f["severity"] for f in findings)
        branch_stats = {}
        for branch in branches:
            branch_findings = [f for f in findings if as_text(f.get("branch", branch)) == branch]
            branch_counts = Counter(_severity(f) for f in branch_findings)
            total = len(branch_findings) or 1
            branch_stats[branch] = {
                "findings": len(branch_findings),
                "counts": dict(branch_counts),
                "clean_ratio": round(1.0 - branch_counts.get("blocker", 0) / total, 4),
                "toolchain_compatible": True,
            }
        patch_lines = ["diff --git a/lint-fixes.patch b/lint-fixes.patch", "--- a/lint-fixes.patch", "+++ b/lint-fixes.patch"]
        for finding in findings:
            if _severity(finding) in {"blocker", "critical"} and finding.get("fix"):
                patch_lines.append(
                    f"# {finding.get('file')}:{finding.get('line')} {finding.get('rule')}"
                )
                patch_lines.append(f"+{finding['fix']}")
        patch = "\n".join(patch_lines) + "\n"
        report = {
            "rule_sets": rules,
            "image": as_text(inputs.get("image", "")),
            "branches": branch_stats,
            "findings": findings,
            "summary": dict(counts),
            "blocked": counts.get("blocker", 0) > 0,
        }
        coverage = {
            "branches": branches,
            "rule_sets": rules,
            "by_branch": {
                branch: {
                    "rules_covered": len(rules),
                    "clean_ratio": branch_stats[branch]["clean_ratio"],
                }
                for branch in branches
            },
            "auto_fixable": sum(
                1 for f in findings if f.get("fix") and _severity(f) in {"blocker", "critical"}
            ),
        }
        fallback = {
            "summary": f"{counts.get('blocker', 0)} blocker, {counts.get('critical', 0)} critical findings",
            "recommendations": ["review auto-fix patch before any merge", "add MISRA regression tests"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是汽车嵌入式软件静态分析专家，只依据给定的 MISRA 检查结果作答。",
            user=to_json({"rules": rules, "counts": dict(counts), "blocked": report["blocked"]}),
            fallback=fallback,
        )
        report["narrative"] = note
        return [("report.json", report), ("coverage.json", coverage), ("fix.patch", patch)], tokens


class TraceabilityMatrix(DomainHandler):
    name = "traceability_matrix"
    us = ("US-302", "US-317")
    required = ("req",)
    description = "需求-代码/设计-测试/证据三元追溯矩阵与缺口清单"

    ISO_CLAUSE = {
        "D": "ISO 26262-4:2018 §6.4.2",
        "C": "ISO 26262-4:2018 §6.4.3",
        "B": "ISO 26262-4:2018 §6.4.4",
        "A": "ISO 26262-4:2018 §6.4.5",
    }

    async def run(self, inputs, ctx, step):
        requirements = as_records(inputs.get("req"))
        code = as_records(inputs.get("code") or inputs.get("design"))
        tests = as_records(inputs.get("test") or inputs.get("evidence"))
        standard = as_text(inputs.get("standard", "aspice"))

        def req_key(record):
            return as_text(pick(record, "requirement_id", "req_id", "safety_requirement_id", "id", default=""))

        code_map: dict[str, list[str]] = defaultdict(list)
        for record in code:
            code_map[req_key(record)].append(
                as_text(pick(record, "id", "commit", "file", "design_id", default="code"))
            )
        test_map: dict[str, list[str]] = defaultdict(list)
        for record in tests:
            test_map[req_key(record)].append(
                as_text(pick(record, "id", "test_id", "evidence_id", default="test"))
            )

        rows = []
        requirement_ids = set()
        for record in requirements:
            rid = req_key(record)
            requirement_ids.add(rid)
            has_code = bool(code_map.get(rid))
            has_test = bool(test_map.get(rid))
            if not has_code and not has_test:
                state = "orphan"
            elif not has_code:
                state = "no_implementation"
            elif not has_test:
                state = "unverified"
            else:
                state = "verified"
            row = {
                "requirement": rid,
                "asil": as_text(pick(record, "asil", "level", default="")),
                "code": ";".join(code_map.get(rid, [])),
                "test": ";".join(test_map.get(rid, [])),
                "state": state,
            }
            if standard == "iso26262":
                row["clause"] = self.ISO_CLAUSE.get(row["asil"].upper(), "ISO 26262-8:2018 §6")
                if state in {"no_implementation", "unverified"}:
                    row["clause_gap"] = row["clause"]
            rows.append(row)

        unlinked_code = [item for key, items in code_map.items() if key not in requirement_ids for item in items]
        unlinked_test = [item for key, items in test_map.items() if key not in requirement_ids for item in items]
        gaps = {
            "orphan_requirements": [r["requirement"] for r in rows if r["state"] == "orphan"],
            "unverified_requirements": [r["requirement"] for r in rows if r["state"] == "unverified"],
            "no_implementation": [r["requirement"] for r in rows if r["state"] == "no_implementation"],
            "unlinked_code": unlinked_code,
            "unlinked_tests": unlinked_test,
        }
        gap_lines = [f"# {standard.upper()} 追溯缺口", ""]
        for key, values in gaps.items():
            gap_lines.append(f"- {key}: {', '.join(values) if values else 'none'}")
        if standard == "iso26262":
            gap_lines.append("")
            gap_lines.append("阻断级缺口须引用 ISO 26262 条款并由安全经理签批。")
        fallback = {
            "summary": f"{len(gaps['orphan_requirements'])} orphan, {len(gaps['unverified_requirements'])} unverified",
            "recommendations": ["link every requirement to code and test evidence"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 ASPICE/ISO 26262 追溯性评审专家，不臆造关联。",
            user=to_json({"standard": standard, "gaps": gaps}),
            fallback=fallback,
        )
        gaps["narrative"] = note
        return [
            ("trace-matrix.xlsx", to_csv(rows, ["requirement", "asil", "code", "test", "state", "clause", "clause_gap"])),
            ("gaps.md", "\n".join(gap_lines) + "\n"),
        ], tokens


class BranchDiffMatrix(DomainHandler):
    name = "branch_diff_matrix"
    us = ("US-303",)
    required = ("workdir",)
    description = "跨车型分支接口/资源键/配置项结构化差异矩阵"

    async def run(self, inputs, ctx, step):
        workdir = as_dict(inputs.get("workdir"))
        records = as_records(workdir.get("variants") or workdir.get("files") or workdir.get("diffs"))
        if not records:
            records = as_records(inputs.get("baseline"))
        dimensions = [as_text(d) for d in (inputs.get("dimensions") or ["interface_sig", "config_item"])]
        mode = as_text(inputs.get("mode", "semantic"))
        branches = fan_out_values(inputs, ctx, "branches") or sorted(
            {as_text(pick(r, "branch", default="main")) for r in records}
        )
        by_key: dict[str, dict[str, dict[str, Any]]] = defaultdict(dict)
        for record in records:
            key = as_text(pick(record, "key", "parameter", "name", default=""))
            branch = as_text(pick(record, "branch", default="main"))
            by_key[key][branch] = record
        rows = []
        for key, per_branch in sorted(by_key.items()):
            record = next(iter(per_branch.values()))
            dimension = as_text(pick(record, "dimension", default="config_item"))
            if dimension not in dimensions:
                continue
            values = {branch: as_text(pick(rec, "value", default="")) for branch, rec in per_branch.items()}
            comments = {branch: as_text(pick(rec, "comment", default="")) for branch, rec in per_branch.items()}
            if mode == "semantic" and len(set(values.values())) == 1 and len(set(comments.values())) > 1:
                continue
            distinct = set(values.values())
            changed = len(distinct) > 1 or len(per_branch) < len(branches)
            fusa = dimension == "interface_sig" and any(
                token in key.lower() for token in ("cmd", "torque", "brake", "steer", "throttle")
            )
            rows.append(
                {
                    "key": key,
                    "dimension": dimension,
                    "changed": changed,
                    "branches_present": ",".join(sorted(per_branch)),
                    "values": to_json(values),
                    "comments": to_json(comments),
                    "safety_review": fusa and changed,
                }
            )
        summary = {
            "mode": mode,
            "dimensions": dimensions,
            "branches": branches,
            "changed": sum(1 for r in rows if r["changed"]),
            "safety_review": [r["key"] for r in rows if r["safety_review"]],
            "rows": rows,
        }
        fallback = {
            "summary": f"{summary['changed']} cross-model differences; no automatic merge",
            "recommendations": ["route safety-relevant interface changes to functional safety review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是车载软件跨车型分支差异分析专家，禁止建议自动合并。",
            user=to_json(summary),
            fallback=fallback,
        )
        summary["narrative"] = note
        return [
            ("impact-matrix.csv", to_csv(rows, ["key", "dimension", "changed", "branches_present", "values", "safety_review"])),
            ("per-model-summary.json", summary),
        ], tokens


class EventLogCluster(DomainHandler):
    name = "event_log_cluster"
    us = ("US-304", "US-313", "US-345", "US-362")
    required = ("profile",)
    description = "OTA/路试 HIL/MES 接口/SIEM 日志归一化、聚类与 Top N 摘要"

    ATTACK_MAP: ClassVar[dict[str, str]] = {
        "brute": "T1110",
        "login": "T1078",
        "scan": "T1595",
        "exfil": "T1041",
        "powershell": "T1059.001",
        "credential": "T1003",
    }

    async def run(self, inputs, ctx, step):
        profile = as_text(inputs.get("profile", "generic"))
        records: list[dict[str, Any]] = []
        for key in ("logs", "hil", "alerts", "pentest", "baseline", "records"):
            records.extend(as_records(inputs.get(key)))
        min_size = as_int(inputs.get("min_size") or ctx_param(ctx, "cluster_min_size", 1), 1)
        top_n = as_int(inputs.get("top_n") or ctx_param(ctx, "top_n", 10), 10)
        feature_keys = {
            "ota": ("code", "message", "version"),
            "road_hil": ("code", "ecu", "message"),
            "interface": ("code", "interface", "message"),
            "siem": ("rule", "source_ip", "user", "message"),
        }.get(profile, ("code", "message"))
        clusters = cluster_records(records, feature_keys, min_size=min_size)[:top_n]
        pentest_signatures = [
            normalize_log(pick(r, "signature", "message", default="")) for r in as_records(inputs.get("pentest"))
        ]
        for cluster in clusters:
            cluster["sample"] = {
                key: redact_text(value) for key, value in cluster["sample"].items()
            }
            if profile == "siem":
                message = as_text(cluster["sample"].get("message", "")).lower()
                techniques = [tid for keyword, tid in self.ATTACK_MAP.items() if keyword in message]
                authorized = any(sig and sig in normalize_log(message) for sig in pentest_signatures)
                cluster["attack"] = techniques or ["T1078"]
                cluster["severity"] = "low" if authorized else ("high" if len(cluster["attack"]) > 1 else "medium")
                if authorized:
                    cluster["note"] = "authorized pentest overlap; downgraded"
        summary = {
            "profile": profile,
            "input_events": len(records),
            "clusters": clusters,
            "top_n": top_n,
            "min_size": min_size,
        }
        fallback = {
            "summary": f"{len(clusters)} clusters from {len(records)} events",
            "recommendations": ["validate top clusters against source systems"],
        }
        note, tokens = await narrative(
            ctx,
            system=f"你是 {profile} 日志归因专家，输出摘要不得包含 VIN 或精确位置。",
            user=to_json(summary),
            fallback=fallback,
        )
        summary["narrative"] = note
        if profile in {"siem", "interface"}:
            md = to_markdown(
                "日志聚类分诊",
                {
                    "摘要": note.get("summary", ""),
                    "事件簇": [
                        {
                            "cluster": c["cluster_id"],
                            "size": c["size"],
                            "signature": c["signature"],
                            "severity": c.get("severity", ""),
                            "note": c.get("note", ""),
                        }
                        for c in clusters
                    ],
                },
            )
            return [("soc-triage.md", md), ("clusters.json", summary)], tokens
        samples = [cluster["sample"] for cluster in clusters]
        return [("clusters.json", summary), ("samples.json", samples)], tokens


class TestcaseDraft(DomainHandler):
    name = "testcase_draft"
    us = ("US-314",)
    required = ("req",)
    description = "依据需求与 diff 生成正向/异常测试用例草案与覆盖映射"

    async def run(self, inputs, ctx, step):
        requirements = as_records(inputs.get("req"))
        diff = as_records(inputs.get("diff"))
        requested = [as_text(r) for r in (fan_out_values(inputs, ctx, "requirement_ids") or [])]
        count = as_int(inputs.get("n") or ctx_param(ctx, "cases_per_requirement", 3), 3)
        level = as_text(inputs.get("level", "system"))
        include_asil = bool(inputs.get("asil", True))
        diffs_by_req: dict[str, list[str]] = defaultdict(list)
        for record in diff:
            diffs_by_req[as_text(pick(record, "requirement_id", "req_id", default=""))].append(
                as_text(pick(record, "file", "path", default="change"))
            )
        cases = []
        coverage = []
        for record in requirements:
            rid = as_text(pick(record, "id", "requirement_id", default=""))
            if requested and rid not in requested:
                continue
            positives = max(2, count - 1)
            generated = [("positive", index) for index in range(positives)]
            generated.append(("negative", 0))
            files = diffs_by_req.get(rid, [])
            for kind, index in generated:
                case_id = f"TC-{rid}-{kind[:3].upper()}-{index + 1}"
                cases.append(
                    {
                        "case_id": case_id,
                        "requirement": rid,
                        "level": level,
                        "kind": kind,
                        "title": f"{rid} {'正向场景' if kind == 'positive' else '异常/边界场景'} {index + 1}",
                        "precondition": as_text(pick(record, "text", "description", default="")),
                        "steps": "构造输入 → 执行 → 校验期望输出",
                        "expected": "满足需求验收准则" if kind == "positive" else "给出明确错误码且不产生副作用",
                        "covers": ";".join(files),
                        "asil": as_text(pick(record, "asil", default="")) if include_asil else "",
                    }
                )
            coverage.append(
                {
                    "requirement": rid,
                    "cases": len(generated),
                    "covered_files": ";".join(files),
                    "incremental_value": "low" if not files else "high",
                }
            )
        md_lines = ["# 测试用例草案", "", f"级别：{level}", ""]
        for case in cases:
            md_lines.extend(
                [
                    f"## {case['case_id']} {case['title']}",
                    f"- 类型：{case['kind']}",
                    f"- 前置：{case['precondition']}",
                    f"- 步骤：{case['steps']}",
                    f"- 期望：{case['expected']}",
                    f"- 覆盖：{case['covers'] or '未关联 diff'}",
                    f"- ASIL：{case['asil'] or 'n/a'}",
                    "",
                ]
            )
        fallback = {
            "summary": f"generated {len(cases)} draft cases for {len(coverage)} requirements",
            "recommendations": ["functional safety review required for ASIL-tagged cases"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是汽车软件测试架构师，只生成草案，不写入测试管理系统。",
            user=to_json({"requirements": len(coverage), "cases": len(cases), "level": level}),
            fallback=fallback,
        )
        md_lines.append(f"> {note.get('summary', '')}")
        return [
            ("testcases.md", "\n".join(md_lines)),
            ("coverage-map.csv", to_csv(coverage, ["requirement", "cases", "covered_files", "incremental_value"])),
        ], tokens