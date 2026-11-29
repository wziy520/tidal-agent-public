"""Process engineering domain handlers (US-309..311, US-339)."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from domain_handlers.mfg.support import (
    DomainHandler,
    as_float,
    as_int,
    as_records,
    as_text,
    cluster_records,
    cpk,
    ctx_param,
    fan_out_values,
    mean,
    narrative,
    numeric_series,
    percentile,
    pick,
    relative_drift,
    to_csv,
    to_json,
    to_markdown,
)


def _process_key(record: dict[str, Any]) -> str:
    return as_text(pick(record, "process", "operation", "op", "process_no", default=""))


class ProcessDocConsistency(DomainHandler):
    name = "process_doc_consistency"
    us = ("US-309",)
    required = ("pfmea", "cp", "wi")
    description = "PFMEA/控制计划/作业指导书按工序-特性-控制方法三文件对齐"

    async def run(self, inputs, ctx, step):
        pfmea = as_records(inputs.get("pfmea"))
        control = as_records(inputs.get("cp"))
        instruction = as_records(inputs.get("wi"))
        version_guard = bool(inputs.get("version_guard", True))
        requested = [as_text(p) for p in fan_out_values(inputs, ctx, "processes")]

        def index(records):
            out = {}
            for record in records:
                key = _process_key(record)
                out[key] = record
            return out

        pfmea_by = index(pfmea)
        cp_by = index(control)
        wi_by = index(instruction)
        keys = sorted(set(pfmea_by) | set(cp_by) | set(wi_by) | (set(requested) if requested else set()))
        if requested:
            keys = [key for key in keys if key in requested]
        rows = []
        for key in keys:
            p = pfmea_by.get(key, {})
            c = cp_by.get(key, {})
            w = wi_by.get(key, {})
            gaps = []
            if not c:
                gaps.append("missing_control_plan")
            if not w:
                gaps.append("missing_work_instruction")
            p_control = as_text(pick(p, "control", "control_method", default=""))
            c_control = as_text(pick(c, "control", "control_method", default=""))
            w_control = as_text(pick(w, "control", "control_method", default=""))
            if p_control and c_control and p_control != c_control:
                gaps.append("control_method_mismatch")
            if c_control and w_control and c_control != w_control:
                gaps.append("work_instruction_mismatch")
            p_char = as_text(pick(p, "characteristic", "special_characteristic", default=""))
            c_char = as_text(pick(c, "characteristic", "special_characteristic", default=""))
            if p_char and c_char and p_char != c_char:
                gaps.append("characteristic_mismatch")
            versions = {
                as_text(pick(record, "version", default=""))
                for record in (p, c, w)
                if as_text(pick(record, "version", default=""))
            }
            version_mismatch = len(versions) > 1
            if version_mismatch:
                gaps.append("version_mismatch")
            severity = "block" if version_guard and version_mismatch else ("major" if gaps else "none")
            rows.append(
                {
                    "process": key,
                    "pfmea_control": p_control,
                    "cp_control": c_control,
                    "wi_control": w_control,
                    "characteristic": p_char or c_char,
                    "versions": ";".join(sorted(versions)),
                    "gaps": ";".join(gaps),
                    "severity": severity,
                }
            )
        if not rows:
            rows = [
                {
                    "process": "",
                    "pfmea_control": "",
                    "cp_control": "",
                    "wi_control": "",
                    "characteristic": "",
                    "versions": "",
                    "gaps": "no_process_data",
                    "severity": "major",
                }
            ]
        fallback = {
            "summary": f"{sum(1 for r in rows if r['gaps'])} process gaps; version mismatch blocks conclusions",
            "recommendations": ["align control plan and work instruction before PFMEA release"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 IATF 16949 工艺文件一致性审核专家，版本不一致优先阻断。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("consistency-gaps.xlsx", to_csv(rows))], tokens


class PfmeaDraft(DomainHandler):
    name = "pfmea_draft"
    us = ("US-310",)
    required = ("history",)
    description = "历史 8D/PFMEA/知识库复用生成 PFMEA 草稿与置信度"

    async def run(self, inputs, ctx, step):
        history = as_records(inputs.get("history"))
        knowledge = as_records(inputs.get("kb"))
        min_conf = as_float(inputs.get("min_conf") or ctx_param(ctx, "min_confidence", 0.6), 0.6)
        processes = [as_text(p) for p in fan_out_values(inputs, ctx, "process_types")]
        pooled = history + knowledge
        groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for record in pooled:
            process = _process_key(record) or as_text(pick(record, "process_type", default=""))
            failure = as_text(pick(record, "failure_mode", "mode", "root_cause", default=""))
            groups[(process, failure)].append(record)
        total = max(1, len(pooled))
        rows = []
        for (process, failure), records in sorted(groups.items()):
            if processes and process not in processes:
                continue
            occurrences = len(records)
            explicit = [as_float(pick(r, "confidence", default=0.0)) for r in records]
            confidence = round(max(max(explicit, default=0.0), occurrences / total), 3)
            if confidence < min_conf:
                continue
            severity = max(as_int(pick(r, "severity", default=7), 7) for r in records)
            occurrence = max(as_int(pick(r, "occurrence", default=4), 4) for r in records)
            detection = max(as_int(pick(r, "detection", default=3), 3) for r in records)
            source = as_text(pick(records[0], "source", "project", "id", default="history"))
            rows.append(
                {
                    "process": process,
                    "failure_mode": failure,
                    "source": source,
                    "occurrences": occurrences,
                    "confidence": confidence,
                    "severity_suggest": severity,
                    "occurrence_suggest": occurrence,
                    "detection_suggest": detection,
                    "confirmation": "pending_process_and_quality_review",
                }
            )
        for process in processes:
            if not any(row["process"] == process for row in rows):
                rows.append(
                    {
                        "process": process,
                        "failure_mode": "no_history_reuse",
                        "source": "none",
                        "occurrences": 0,
                        "confidence": 0.0,
                        "severity_suggest": 7,
                        "occurrence_suggest": 4,
                        "detection_suggest": 3,
                        "confirmation": "needs_new_fmea",
                    }
                )
        fallback = {
            "summary": f"{len(rows)} PFMEA draft rows; S/O/D values require process and quality confirmation",
            "recommendations": ["cite project/year/8D source for every reused failure mode"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 PFMEA 工艺失效分析专家，S/O/D 仅为建议值。",
            user=to_json(rows),
            fallback=fallback,
        )
        for row in rows:
            row["note"] = note.get("summary", "")
        return [("pfmea-draft.xlsx", to_csv(rows))], tokens


class ProcessStatisticsReview(DomainHandler):
    name = "process_statistics_review"
    us = ("US-311", "US-339")
    required = ("mode",)
    description = "工艺参数窗口/P5-P50-P95/CPK/漂移统计与 SPC 异常簇复盘"

    async def run(self, inputs, ctx, step):
        mode = as_text(inputs.get("mode", "window"))
        if mode == "spc":
            return await self._spc(inputs, ctx, step)
        return await self._window(inputs, ctx, step)

    async def _window(self, inputs, ctx, step):
        stats = as_records(inputs.get("stats"))
        requested = [as_text(p) for p in (inputs.get("params") or [])]
        drift_weeks = as_int(inputs.get("drift_weeks") or 4, 4)
        rows = []
        for record in stats:
            param = as_text(pick(record, "param", "parameter", "name", default=""))
            if requested and param not in requested:
                continue
            values = numeric_series(record)
            if not values:
                continue
            lsl = pick(record, "lsl", "lower")
            usl = pick(record, "usl", "upper")
            capability = cpk(values, as_float(lsl), as_float(usl)) if lsl is not None and usl is not None else None
            drift = relative_drift(values)
            rows.append(
                {
                    "parameter": param,
                    "factory": as_text(pick(record, "factory", "plant", default="")),
                    "n": len(values),
                    "mean": round(mean(values), 4),
                    "p5": round(percentile(values, 5), 4),
                    "p50": round(percentile(values, 50), 4),
                    "p95": round(percentile(values, 95), 4),
                    "cpk": capability,
                    "drift": drift,
                    "drift_weeks": drift_weeks,
                    "warning": capability is not None and capability < 1.33 or abs(drift) >= 0.1,
                }
            )
        if not rows:
            rows = [
                {
                    "parameter": "",
                    "factory": "",
                    "n": 0,
                    "mean": 0.0,
                    "p5": 0.0,
                    "p50": 0.0,
                    "p95": 0.0,
                    "cpk": None,
                    "drift": 0.0,
                    "drift_weeks": drift_weeks,
                    "warning": False,
                }
            ]
        fallback = {
            "summary": f"{sum(1 for r in rows if r['warning'])} parameters show drift/capability warnings",
            "recommendations": ["verify upstream changes before adjusting process parameters"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是制造工艺统计专家，只基于聚合统计给预警，不调参。",
            user=to_json(rows),
            fallback=fallback,
        )
        md = to_markdown(
            "工艺参数窗口统计",
            {
                "摘要": note.get("summary", ""),
                "统计": rows,
                "说明": "原始明细仅在加密临时卷存在，任务结束擦除。",
            },
        )
        return [("parameter-window.md", md)], tokens

    async def _spc(self, inputs, ctx, step):
        alerts = as_records(inputs.get("alerts"))
        shifts = as_records(inputs.get("shifts"))
        min_size = as_int(inputs.get("min_size") or ctx_param(ctx, "cluster_min_size", 5), 5)
        clusters = cluster_records(alerts, ("line", "param", "shift", "code"), min_size=min_size)
        safety_stop = [
            as_text(pick(record, "line", default=""))
            for record in alerts
            if bool(pick(record, "safety", "safety_characteristic", default=False))
        ]
        rows = []
        for cluster in clusters:
            sample = cluster["sample"]
            rows.append(
                {
                    "cluster": cluster["cluster_id"],
                    "size": cluster["size"],
                    "line": as_text(pick(sample, "line", default="")),
                    "param": as_text(pick(sample, "param", "parameter", default="")),
                    "shift": as_text(pick(sample, "shift", default="")),
                    "code": as_text(pick(sample, "code", default="")),
                    "likely_false_positive": cluster["size"] < min_size * 2,
                }
            )
        payload = {
            "alerts": len(alerts),
            "shifts": shifts,
            "min_size": min_size,
            "clusters": rows,
            "safety_stop_lines": sorted(set(safety_stop)),
        }
        fallback = {
            "summary": f"{len(rows)} SPC clusters; safety characteristics require immediate line stop",
            "recommendations": ["investigate shift-concentrated clusters first"],
        }
        note, tokens = await narrative(
            ctx,
            system="你是 SPC 质量工程师，安全特性异常必须立即停线升级。",
            user=to_json(rows),
            fallback=fallback,
        )
        payload["narrative"] = note
        md = to_markdown(
            "SPC 异常复盘",
            {
                "摘要": note.get("summary", ""),
                "安全特性停线": payload["safety_stop_lines"] or ["none"],
                "聚类": rows,
            },
        )
        return [("spc-review.md", md), ("clusters.json", payload)], tokens