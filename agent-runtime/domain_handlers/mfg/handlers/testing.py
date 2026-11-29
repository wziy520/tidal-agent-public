"""Test, calibration and functional-safety domain handlers (US-312..321)."""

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
    fan_out_values,
    mean,
    narrative,
    numeric_series,
    pick,
    to_csv,
    to_json,
    to_markdown,
)


class ReportExtract(DomainHandler):
    name = "report_extract"
    us = ("US-312", "US-332")
    required = ("docs",)
    description = "DV/PV/HIL/SIL/road 或 AEC-Q 报告条件-结果-结论抽取（保留时序）"

    async def run(self, inputs, ctx, step):
        docs = as_records(inputs.get("docs"))
        schema = as_text(inputs.get("schema", "dvpv"))
        keep_sequence = bool(inputs.get("keep_sequence", True))
        extracted = []
        for index, doc in enumerate(docs):
            report = {
                "report": as_text(pick(doc, "id", "report_id", "name", default=f"report-{index + 1}")),
                "type": as_text(pick(doc, "type", "report_type", default="")),
                "sequence": as_int(pick(doc, "sequence", "order", default=index), index),
                "conditions": pick(doc, "conditions", "test_conditions", default={}),
                "results": pick(doc, "results", "measurements", default=[]),
                "verdict": as_text(pick(doc, "verdict", "judgement", "result", default="unknown")),
                "conclusion": as_text(pick(doc, "conclusion", "summary", default="")),
                "retest": bool(pick(doc, "retest", "is_retest", default=False)),
                "restricted": bool(pick(doc, "restricted", default=False)),
                "failures": pick(doc, "failures", default=[]),
                "device_family": as_text(pick(doc, "device_family", "family", default="")),
                "test_type": as_text(pick(doc, "test_type", default="")),
                "duration_h": as_float(pick(doc, "duration_h", "duration", default=0.0)),
            }
            extracted.append(report)
        if keep_sequence:
            extracted.sort(key=lambda item: item["sequence"])
        if schema == "aecq":
            rows = [
                {
                    "report": item["report"],
                    "device_family": item["device_family"],
                    "test_type": item["test_type"],
                    "duration_h": item["duration_h"],
                    "failures": len(item["failures"]),
                    "verdict": item["verdict"],
                    "conclusion": item["conclusion"],
                }
                for item in extracted
            ]
            fallback = {
                "summary": f"{len(rows)} AEC-Q reports normalized without customer names",
                "recommendations": ["compare abnormal lots against same-process baseline"],
            }
            note, tokens = await narrative(
                ctx,
                system="你是 AEC-Q 可靠性数据工程师，客户名称必须脱敏。",
                user=to_json(rows),
                fallback=fallback,
            )
            for row in rows:
                row["note"] = note.get("summary", "")
            return [("reliability-trend.xlsx", to_csv(rows))], tokens
        rows = [
            {
                "report": item["report"],
                "type": item["type"],
                "verdict": item["verdict"],
                "conclusion": item["conclusion"],
                "retest": item["retest"],
                "restricted": item["restricted"],
                "failures": len(item["failures"]),
            }
            for item in extracted
        ]
        fallback = {
            "summary": f"{len(rows)} reports extracted; retest conclusions kept in time order",
            "recommendations": ["flag restricted pages before sharing"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是试验报告结构化专家，保留复测结论与时间顺序，不合并。",
            user=to_json(rows),
            fallback=fallback,
        )
        return [
            ("test-summary.xlsx", to_csv(rows)),
            ("per-report.json", {"reports": extracted, "narrative": note}),
        ], tokens


class MapDiffReport(DomainHandler):
    name = "map_diff_report"
    us = ("US-315",)
    required = ("diff",)
    description = "标定 MAP 模块变化量/最大幅度/阈值超限报告（原始 MAP 不落盘）"

    async def run(self, inputs, ctx, step):
        records = as_records(inputs.get("diff"))
        thresholds = as_dict(inputs.get("thresholds"))
        a2l = inputs.get("a2l")
        units = {}
        for item in as_records(a2l):
            name = as_text(pick(item, "parameter", "name", default=""))
            units[name] = as_text(pick(item, "unit", default=""))
        rows = []
        for record in records:
            module = as_text(pick(record, "module", "map", default=""))
            parameter = as_text(pick(record, "parameter", "name", default=""))
            before = as_float(pick(record, "a", "before", "old", default=0.0))
            after = as_float(pick(record, "b", "after", "new", default=0.0))
            delta = round(after - before, 4)
            limit = as_float(
                thresholds.get(parameter, thresholds.get(module, thresholds.get("default", 0.0))),
                0.0,
            )
            exceeded = bool(limit) and abs(delta) > limit
            rows.append(
                {
                    "module": module,
                    "parameter": parameter,
                    "before": before,
                    "after": after,
                    "delta": delta,
                    "unit": units.get(parameter, ""),
                    "threshold": limit,
                    "exceeded": exceeded,
                    "bench_review": exceeded,
                }
            )
        stats = {}
        for row in rows:
            entry = stats.setdefault(
                row["module"],
                {"changes": 0, "max_abs_delta": 0.0, "exceeded": 0},
            )
            entry["changes"] += 1
            entry["max_abs_delta"] = max(entry["max_abs_delta"], abs(row["delta"]))
            entry["exceeded"] += int(row["exceeded"])
        fallback = {
            "summary": f"{sum(1 for r in rows if r['exceeded'])} changes exceed safety thresholds",
            "recommendations": ["bench validation required for exceeded modules"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是标定 MAP 差异分析专家，只接收统计摘要，禁止接收原始 MAP。",
            user=to_json(stats),
            fallback=fallback,
        )
        md = to_markdown(
            "标定 MAP 版本差异",
            {
                "摘要": note.get("summary", ""),
                "模块统计": [{"module": key, **value} for key, value in sorted(stats.items())],
                "变化明细": rows,
            },
        )
        return [("cal-diff.md", md), ("diff.csv", to_csv(rows)), ("stats.json", {"modules": stats, "narrative": note})], tokens


class ConditionSliceReport(DomainHandler):
    name = "condition_slice_report"
    us = ("US-316",)
    required = ("session",)
    description = "工况回放事件触发切片、版本对齐与关键参数统计"

    async def run(self, inputs, ctx, step):
        session = as_dict(inputs.get("session"))
        samples = as_records(session.get("samples") or session.get("events") or inputs.get("session"))
        event_types = [as_text(e) for e in (inputs.get("events") or [])]
        version = as_text(inputs.get("version", session.get("version", "")))
        statistic_keys = [as_text(k) for k in (inputs.get("stats") or [])]
        restricted = bool(session.get("restricted")) or session.get("permitted") is False
        slices = []
        for event in event_types or ["all"]:
            members = [
                record
                for record in samples
                if event == "all" or as_text(pick(record, "event", "type", default="")) == event
            ]
            stats = {}
            for key in statistic_keys:
                values = numeric_series([pick(record, key, default=0.0) for record in members])
                stats[key] = round(mean(values), 4) if values else None
            start = min((as_text(pick(r, "ts", default="")) for r in members), default="")
            end = max((as_text(pick(r, "ts", default="")) for r in members), default="")
            slices.append(
                {
                    "event": event,
                    "samples": len(members),
                    "window": {"start": start, "end": end},
                    "stats": stats,
                    "version": version,
                    "restricted": restricted,
                    "content_available": not restricted,
                }
            )
        fallback = {
            "summary": f"{len(slices)} event slices aligned to calibration version {version or 'unknown'}",
            "recommendations": ["do not expose raw traces when restricted"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是标定工况回放分析专家，只输出统计摘要与时间窗。",
            user=to_json(slices),
            fallback=fallback,
        )
        md = to_markdown(
            "工况回放切片报告",
            {"摘要": note.get("summary", ""), "切片": slices},
        )
        return [("cal-report.md", md), ("slice-index.json", {"slices": slices, "narrative": note})], tokens


class HaraDraft(DomainHandler):
    name = "hara_draft"
    us = ("US-318",)
    required = ("arch",)
    description = "每功能≥3 候选 HARA 场景、S/E/C 初评与安全案例草稿"

    SCENARIO_TEMPLATES = (
        ("非预期功能激活", "unintended_activation"),
        ("功能丧失/降级", "loss_of_function"),
        ("响应延迟或错误", "delayed_or_wrong_response"),
    )

    @staticmethod
    def _asil(severity: int, exposure: int, controllability: int) -> str:
        score = severity + exposure + controllability
        if score >= 8:
            return "D"
        if score >= 7:
            return "C"
        if score >= 5:
            return "B"
        if score >= 4:
            return "A"
        return "QM"

    async def run(self, inputs, ctx, step):
        functions = [as_text(f) for f in fan_out_values(inputs, ctx, "functions")]
        if not functions:
            functions = [as_text(pick(record, "function", "name", default="")) for record in as_records(inputs.get("arch"))]
            functions = [f for f in functions if f] or ["unspecified_function"]
        history = as_records(inputs.get("hara"))
        incidents = as_records(inputs.get("incidents"))
        rows = []
        for function in functions:
            related_history = [r for r in history if function in as_text(r)]
            related_incidents = [i for i in incidents if function in as_text(i)]
            for index, (scenario, code) in enumerate(self.SCENARIO_TEMPLATES):
                source = related_history[index % len(related_history)] if related_history else {}
                severity = as_int(pick(source, "severity", "S", default=2), 2) or 2
                exposure = as_int(pick(source, "exposure", "E", default=3), 3) or 3
                controllability = as_int(pick(source, "controllability", "C", default=2), 2) or 2
                rows.append(
                    {
                        "function": function,
                        "scenario": scenario,
                        "scenario_code": code,
                        "severity": severity,
                        "exposure": exposure,
                        "controllability": controllability,
                        "asil_suggest": self._asil(severity, exposure, controllability),
                        "source": as_text(pick(source, "id", "source", default="template")),
                        "incident_refs": len(related_incidents),
                        "confirmation": "HARA_review_required",
                    }
                )
        fallback = {
            "summary": f"{len(rows)} HARA candidates for {len(functions)} functions",
            "recommendations": ["do not copy historical ratings; confirm in HARA review"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 ISO 26262 HARA 专家，输出候选场景与初评，不替代评审会。",
            user=to_json(rows[:12]),
            fallback=fallback,
        )
        md = to_markdown(
            "安全案例章节草稿",
            {
                "摘要": note.get("summary", ""),
                "功能范围": functions,
                "HARA 候选": rows,
                "声明": "草稿，需 HARA 评审会与安全经理确认。",
            },
        )
        return [("hara-candidates.xlsx", to_csv(rows)), ("safety-case-draft.md", md)], tokens


class NvhReportGen(DomainHandler):
    name = "nvh_report_gen"
    us = ("US-319",)
    required = ("data",)
    description = "NVH 测点/工况/频段频谱结论生成与问题聚类"

    async def run(self, inputs, ctx, step):
        records = as_records(inputs.get("data"))
        bands = [as_text(b) for b in (inputs.get("bands") or ["road_noise", "wind_noise", "powertrain"])]
        rows = []
        issues = []
        groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for record in records:
            point = as_text(pick(record, "measurement_point", "point", "position", default=""))
            band = as_text(pick(record, "band", "frequency_band", default=bands[0] if bands else ""))
            groups[(point, band)].append(record)
        for (point, band), members in sorted(groups.items()):
            levels = [as_float(pick(member, "level", "db", "value", default=0.0)) for member in members]
            threshold = max(as_float(pick(member, "threshold", default=65.0)) for member in members)
            background = any(bool(pick(member, "background_present", "background", default=False)) for member in members)
            peak = max(levels) if levels else 0.0
            row = {
                "measurement_point": point,
                "band": band,
                "samples": len(members),
                "mean_db": round(mean(levels), 2),
                "peak_db": round(peak, 2),
                "threshold_db": threshold,
                "background_present": background,
                "status": "insufficient_data" if not background else ("fail" if peak > threshold else "pass"),
            }
            rows.append(row)
            if not background:
                issues.append(f"{point}/{band}: missing background noise, conclusion skipped")
            elif peak > threshold:
                issues.append(f"{point}/{band}: peak {peak:.1f} dB exceeds {threshold:.1f} dB")
        fallback = {
            "summary": f"{len(rows)} point/band results, {len(issues)} issues",
            "recommendations": ["cluster road/wind/powertrain issues by transfer path"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 NVH 试验分析专家，缺背景噪声时不得给结论。",
            user=to_json(rows),
            fallback=fallback,
        )
        report = to_markdown(
            "NVH 试验报告",
            {"摘要": note.get("summary", ""), "测点结果": rows, "问题": issues or ["none"]},
        )
        issue_rows = [
            {"issue": issue, "band": issue.split("/")[-1] if "/" in issue else ""} for issue in issues
        ] or [{"issue": "none", "band": ""}]
        return [("nvh-report.pptx", report), ("issues.csv", to_csv(issue_rows))], tokens