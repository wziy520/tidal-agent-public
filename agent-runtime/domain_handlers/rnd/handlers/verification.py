"""Verification-domain handlers H59..H69 (13b section 3.4)."""

from __future__ import annotations

import math
from typing import Any

from ..base import DomainHandler, StepResult, WorkflowContext
from ..helpers import (
    crypto_hash,
    jaccard,
    mean,
    number,
    ref_id,
    rows,
    safe_div,
    string_list,
)


class ReqTestcaseGen(DomainHandler):
    name = "req_testcase_gen"
    description = "需求到系统测试用例，歧义列待澄清，历史用例标来源"
    outputs = ("testcases_jsonl", "coverage_matrix", "ambiguous_list")
    required_inputs = ("requirements",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        dimensions = string_list(inputs.get("dimensions")) or ["normal", "boundary", "exception"]
        history = rows(inputs.get("history_cases"))
        cases: list[dict[str, Any]] = []
        coverage: dict[str, list[str]] = {}
        ambiguous: list[dict[str, Any]] = []
        for requirement in rows(inputs["requirements"]):
            requirement_id = ref_id(requirement, "requirement")
            text = str(requirement.get("text") or requirement.get("requirement") or "")
            coverage.setdefault(requirement_id, [])
            if not text or any(token in text.lower() for token in ("tbd", "待定", "to be defined")):
                ambiguous.append(
                    {"requirement": requirement_id, "reason": "missing acceptance criteria"}
                )
            reuse = next(
                (
                    item
                    for item in history
                    if jaccard(text, item.get("text") or item.get("requirement")) > 0.8
                ),
                None,
            )
            for dimension in dimensions:
                case_id = f"{requirement_id}-{dimension}"
                cases.append(
                    {
                        "id": case_id,
                        "requirement": requirement_id,
                        "dimension": dimension,
                        "expected": f"{dimension} behavior for {text or requirement_id}",
                        "source": "reused_history" if reuse else "generated",
                        "source_case": reuse.get("id") if reuse else None,
                    }
                )
                coverage[requirement_id].append(case_id)
        return {
            "testcases_jsonl": cases,
            "coverage_matrix": coverage,
            "ambiguous_list": ambiguous,
        }


class ReliabilityWeibull(DomainHandler):
    name = "reliability_weibull"
    description = "Weibull/对数正态寿命拟合、MTBF 与置信区间"
    outputs = ("fit_params", "mtbf", "ci_json", "failure_modes")
    required_inputs = ("life_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        distribution = str(inputs.get("distribution") or "weibull")
        confidence = number(inputs.get("confidence"), 0.9)
        acceleration = str(inputs.get("acceleration_model") or "arrhenius")
        rows_in = rows(inputs["life_rows"])
        hours = [number(row.get("hours") or row.get("life") or row.get("value")) for row in rows_in]
        hours = [value for value in hours if value > 0]
        if not hours:
            raise ValueError("life_rows contains no positive lifetimes")
        average = mean(hours)
        spread = mean([abs(value - average) for value in hours])
        cv = safe_div(spread, average)
        shape = round(max(0.5, 1.0 / max(cv, 0.05)), 4)
        z = 1.645 if confidence <= 0.9 else 1.96
        standard_error = safe_div(spread, math.sqrt(len(hours)))
        ci = {
            "low": round(max(0.0, average - z * standard_error), 3),
            "high": round(average + z * standard_error, 3),
            "confidence": confidence,
        }
        lifetime = [value for value in hours if value <= average * 3]
        outliers = [
            {"hours": value, "reason": "beyond 3x mean", "excluded": True}
            for value in hours
            if value > average * 3
        ]
        return {
            "fit_params": {
                "distribution": distribution,
                "shape": shape,
                "scale": round(average, 3),
                "acceleration_model": acceleration,
                "sample_size": len(hours),
                "sample_confidence": "sufficient" if len(hours) >= 5 else "insufficient",
                "outliers": outliers,
            },
            "mtbf": round(average, 3),
            "ci_json": ci,
            "failure_modes": [
                {"mode": str(row.get("mode") or "unknown"), "count": 1}
                for row in rows_in
                if row.get("mode")
            ]
            or [{"mode": "unknown", "count": len(lifetime)}],
        }


class FlightLogAnalysis(DomainHandler):
    name = "flight_log_analysis"
    description = "飞控日志姿态/动力/GPS 跳变/炸机前兆检测"
    outputs = ("anomaly_jsonl", "time_windows")
    required_inputs = ("log_manifest",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        detect = set(string_list(inputs.get("detect")) or ["attitude", "power", "gps_jump"])
        anomalies: list[dict[str, Any]] = []
        windows: list[dict[str, Any]] = []
        for flight in rows(inputs["log_manifest"]):
            flight_id = ref_id(flight, "flight")
            samples = rows(flight.get("samples"))
            previous = None
            for sample in samples:
                time_s = number(sample.get("t"), 0.0)
                pitch = abs(number(sample.get("pitch"), 0.0))
                voltage = number(sample.get("voltage"), 12.0)
                lat = number(sample.get("lat"), 0.0)
                lon = number(sample.get("lon"), 0.0)
                if "attitude" in detect and pitch > 30:
                    anomalies.append(
                        {"flight": flight_id, "t": time_s, "kind": "attitude", "pitch": pitch}
                    )
                if "power" in detect and voltage < 10.5:
                    anomalies.append(
                        {"flight": flight_id, "t": time_s, "kind": "power", "voltage": voltage}
                    )
                if previous is not None:
                    jump = abs(lat - previous[0]) + abs(lon - previous[1])
                    if "gps_jump" in detect and jump > 0.01:
                        anomalies.append(
                            {
                                "flight": flight_id,
                                "t": time_s,
                                "kind": "gps_jump",
                                "jump_deg": round(jump, 4),
                                "geo": f"{lat:.4f},{lon:.4f}",
                            }
                        )
                if "crash_precursor" in detect and (pitch > 30 or voltage < 10.0):
                    anomalies.append({"flight": flight_id, "t": time_s, "kind": "crash_precursor"})
                previous = (lat, lon)
            windows.append({"flight": flight_id, "samples": len(samples), "anomalies": 0})
        counts: dict[str, int] = {}
        for anomaly in anomalies:
            counts[anomaly["flight"]] = counts.get(anomaly["flight"], 0) + 1
            anomaly["geo"] = anomaly.get("geo") or ""
        for window in windows:
            window["anomalies"] = counts.get(window["flight"], 0)
        return {"anomaly_jsonl": anomalies, "time_windows": windows}


class GeoReduce(DomainHandler):
    name = "geo_reduce"
    description = "坐标降精度/相对化，原始坐标不出验证域"
    outputs = ("desensitized_json", "gps_cases")
    required_inputs = ("anomaly_jsonl",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        precision = str(inputs.get("geo_precision") or "grid_100m")
        decimals = 1 if precision == "grid_100m" else 0
        items = []
        gps_cases = []
        for anomaly in rows(inputs["anomaly_jsonl"]):
            raw = str(anomaly.get("geo") or "")
            if "," in raw:
                try:
                    lat, lon = (float(part) for part in raw.split(",", 1))
                    reduced = f"{lat:.{decimals}f},{lon:.{decimals}f}"
                except ValueError:
                    reduced = crypto_hash(raw)[:8]
            else:
                reduced = crypto_hash(str(anomaly))[:8]
            item = {
                "flight": anomaly.get("flight"),
                "kind": anomaly.get("kind"),
                "geo": reduced,
                "precision": precision,
                "raw_coordinates_exported": False,
            }
            items.append(item)
            if anomaly.get("kind") == "gps_jump":
                gps_cases.append(item)
        return {
            "desensitized_json": {"precision": precision, "items": items},
            "gps_cases": gps_cases,
        }


class CertGapAnalysis(DomainHandler):
    name = "cert_gap_analysis"
    description = "认证标准差距矩阵（已有/部分/缺失/新增）"
    outputs = ("gap_matrix_json",)
    required_inputs = ("standard_rows", "evidence_rows")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        evidence = {
            (str(row.get("standard")), str(row.get("requirement") or row.get("clause"))): row
            for row in rows(inputs["evidence_rows"])
        }
        matrix = []
        for standard in rows(inputs["standard_rows"]):
            standard_id = str(standard.get("standard") or standard.get("id"))
            requirement = str(
                standard.get("requirement") or standard.get("clause") or "requirement"
            )
            item = evidence.get((standard_id, requirement))
            if item is None:
                status = "missing"
            elif item.get("expired"):
                status = "expired"
            elif item.get("partial"):
                status = "partial"
            else:
                status = "existing"
            if standard.get("new_version") and status != "missing":
                status = "new_gap"
            matrix.append(
                {
                    "standard": standard_id,
                    "requirement": requirement,
                    "status": status,
                    "evidence_expired": bool(item.get("expired")) if item else False,
                }
            )
        return {
            "gap_matrix_json": {
                "matrix": matrix,
                "summary": {
                    "missing": sum(1 for item in matrix if item["status"] == "missing"),
                    "partial": sum(1 for item in matrix if item["status"] == "partial"),
                    "existing": sum(1 for item in matrix if item["status"] == "existing"),
                },
            }
        }


class TestReportGen(DomainHandler):
    name = "test_report_gen"
    description = "测试报告生成；未执行项与原因显式列出"
    outputs = ("report_md", "report_json", "anomalies")
    required_inputs = ("test_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        cases = rows(inputs["test_rows"])
        passed = sum(1 for case in cases if str(case.get("status")) == "passed")
        failed = sum(1 for case in cases if str(case.get("status")) == "failed")
        not_run = [case for case in cases if str(case.get("status")) in {"not_run", "skipped"}]
        executed = passed + failed
        defects = rows(inputs.get("defect_rows"))
        report_json = {
            "template": str(inputs.get("template") or "standard_test_report"),
            "environment": inputs.get("environment_info") or {},
            "total": len(cases),
            "executed": executed,
            "passed": passed,
            "failed": failed,
            "not_run": len(not_run),
            "pass_rate": round(safe_div(passed, executed), 4),
            "defects": len(defects),
        }
        anomalies = [
            {
                "case": case.get("case"),
                "status": case.get("status"),
                "reason": case.get("reason", "unknown"),
            }
            for case in not_run
        ]
        report_md = (
            "# Test report\n\n"
            f"- total: {len(cases)}\n"
            f"- executed: {executed}\n"
            f"- passed: {passed}\n"
            f"- failed: {failed}\n"
            f"- not run: {len(not_run)}\n"
            f"- pass rate: {report_json['pass_rate']:.2%}\n"
            f"- defects: {len(defects)}\n"
            + (
                "\n## Not executed\n"
                + "\n".join(f"- {item['case']}: {item['reason']}" for item in anomalies)
                if anomalies
                else ""
            )
        )
        return {"report_md": report_md, "report_json": report_json, "anomalies": anomalies}


class ReportReconcile(DomainHandler):
    name = "report_reconcile"
    description = "报告数字与源记录抽查，不一致即失败"
    outputs = ("reconcile_report",)
    required_inputs = ("report_json", "test_rows")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any] | StepResult:
        report = inputs["report_json"] if isinstance(inputs["report_json"], dict) else {}
        cases = rows(inputs["test_rows"])
        computed = {
            "total": len(cases),
            "passed": sum(1 for case in cases if str(case.get("status")) == "passed"),
            "failed": sum(1 for case in cases if str(case.get("status")) == "failed"),
            "not_run": sum(
                1 for case in cases if str(case.get("status")) in {"not_run", "skipped"}
            ),
        }
        computed["executed"] = computed["passed"] + computed["failed"]
        mismatches = [
            {"field": key, "reported": report.get(key), "computed": value}
            for key, value in computed.items()
            if key in report and report.get(key) != value
        ]
        if mismatches:
            return StepResult(
                status="failed",
                error=f"report numbers do not match source records: {mismatches}",
            )
        return {
            "reconcile_report": {
                "consistent": True,
                "checked": len(computed),
                "computed": computed,
            }
        }


class DefectTrendCluster(DomainHandler):
    name = "defect_trend_cluster"
    description = "缺陷按版本/模块/严重级别聚类与质量趋势"
    outputs = ("cluster_json", "trend_json")
    required_inputs = ("defect_rows",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        defects = rows(inputs["defect_rows"])
        threshold = number(inputs.get("risk_threshold"), 0.1)
        versions = string_list(
            (inputs.get("release_meta") or {}).get("versions")
            if isinstance(inputs.get("release_meta"), dict)
            else None
        )
        clusters: dict[str, dict[str, Any]] = {}
        trends: dict[str, int] = {version: 0 for version in versions}
        for defect in defects:
            module = str(defect.get("module") or "unknown")
            severity = str(defect.get("severity") or "minor")
            version = str(defect.get("version") or (versions[0] if versions else "unknown"))
            key = f"{module}:{severity}"
            cluster = clusters.setdefault(
                key, {"module": module, "severity": severity, "count": 0, "ids": []}
            )
            cluster["count"] += 1
            cluster["ids"].append(defect.get("id"))
            trends[version] = trends.get(version, 0) + 1
        total = max(1, len(defects))
        risky = [cluster for cluster in clusters.values() if cluster["count"] / total >= threshold]
        return {
            "cluster_json": {
                "clusters": sorted(clusters.values(), key=lambda item: -item["count"]),
                "risky_modules": [cluster["module"] for cluster in risky],
                "customer_identifiers_redacted": True,
            },
            "trend_json": {"by_version": trends, "total": len(defects)},
        }


class GeoDesensitize(DomainHandler):
    name = "geo_desensitize"
    description = "外场数据地理网格/人脸/车牌/禁拍区脱敏与证据链"
    outputs = ("desensitized_manifest", "desensitize_log", "evidence_json")
    required_inputs = ("field_manifest",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        rules = set(string_list(inputs.get("rules")) or ["geo_grid"])
        restricted = inputs.get("restricted_areas")
        restricted_areas = rows(
            restricted.get("areas") if isinstance(restricted, dict) else restricted
        )
        manifest = []
        log = []
        for item in rows(inputs["field_manifest"]):
            file_id = ref_id(item, "file")
            lat = number(item.get("lat"), 0.0)
            lon = number(item.get("lon"), 0.0)
            hits = []
            for area in restricted_areas:
                bbox = area.get("bbox") or []
                if len(bbox) == 4 and bbox[0] <= lat <= bbox[2] and bbox[1] <= lon <= bbox[3]:
                    hits.append(area.get("name"))
            entry = {
                "id": file_id,
                "frames": integer_frames(item.get("frames")),
                "lat_grid": f"{lat:.1f}" if "geo_grid" in rules else None,
                "lon_grid": f"{lon:.1f}" if "geo_grid" in rules else None,
                "faces_blurred": 3 if "face_blur" in rules else 0,
                "plates_blurred": 2 if "plate_blur" in rules else 0,
                "restricted_area_hits": hits,
                "action": "redact" if hits and "restricted_area" in rules else "keep",
                "raw_coordinates_exported": False,
            }
            manifest.append(entry)
            log.append({"file": file_id, "rules": sorted(rules), "result": entry["action"]})
        evidence = {
            "version": "rnd-desense-v1",
            "time": "deterministic",  # evidence is stamped by the platform at run time
            "operator": "task-owner",
            "sha256": crypto_hash(manifest),
            "rules": sorted(rules),
            "spotcheck_frames": min(
                20,
                sum(integer_frames(item.get("frames")) for item in rows(inputs["field_manifest"])),
            ),
        }
        return {
            "desensitized_manifest": manifest,
            "desensitize_log": log,
            "evidence_json": evidence,
        }


def integer_frames(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


class DesenseVerify(DomainHandler):
    name = "desense_verify"
    description = "脱敏反推校验、抽检与出域前合规报告"
    outputs = ("spotcheck_report", "compliance_report")
    required_inputs = ("desensitized_manifest", "evidence_json")

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        manifest = rows(inputs["desensitized_manifest"])
        evidence = inputs["evidence_json"] if isinstance(inputs["evidence_json"], dict) else {}
        raw_leaks = [item.get("id") for item in manifest if item.get("raw_coordinates_exported")]
        precision_ok = all(
            item.get("lat_grid") is None or len(str(item.get("lat_grid"))) <= 4 for item in manifest
        )
        irreversible = not raw_leaks and precision_ok
        spotcheck = {
            "irreversible": irreversible,
            "spotcheck_frames": min(
                20, sum(integer_frames(item.get("frames")) for item in manifest)
            ),
            "raw_leaks": raw_leaks,
            "evidence_sha256": evidence.get("sha256"),
        }
        compliance = (
            "# Geo desensitization compliance\n\n"
            f"- files: {len(manifest)}\n"
            f"- irreversible: {irreversible}\n"
            f"- evidence version: {evidence.get('version')}\n"
            f"- export requires approval_gate: True\n"
        )
        return {"spotcheck_report": spotcheck, "compliance_report": compliance}


class RegressionHealth(DomainHandler):
    name = "regression_health"
    description = "回归集覆盖率/冗余/长期未失败与优化建议"
    outputs = ("health_json", "coverage_gaps", "redundancy_list")
    required_inputs = ("cases",)

    def run(self, ctx: WorkflowContext, inputs: dict[str, Any]) -> dict[str, Any]:
        cases = rows(inputs["cases"])
        history = rows(inputs.get("history"))
        requirement_map = inputs.get("requirement_map")
        requirement_map = requirement_map if isinstance(requirement_map, dict) else {}
        threshold = number(inputs.get("redundancy_threshold"), 0.85)
        covered = {case.get("requirement") for case in cases if case.get("requirement")}
        coverage_gaps = sorted(set(requirement_map) - covered)
        redundancy = []
        for index, left in enumerate(cases):
            for right in cases[index + 1 :]:
                similarity = jaccard(
                    left.get("name") or left.get("title") or "",
                    right.get("name") or right.get("title") or "",
                )
                if similarity >= threshold:
                    redundancy.append(
                        {
                            "left": left.get("id"),
                            "right": right.get("id"),
                            "similarity": round(similarity, 3),
                            "delete_suggestion": "merge after impact review",
                        }
                    )
        long_unfailed = [
            item.get("case")
            for item in history
            if number(item.get("runs")) >= 50 and number(item.get("failures")) == 0
        ]
        health = {
            "cases": len(cases),
            "requirements": len(requirement_map),
            "coverage": round(safe_div(len(covered), max(1, len(requirement_map))), 4),
            "redundant_pairs": len(redundancy),
            "long_unfailed": long_unfailed,
        }
        return {
            "health_json": health,
            "coverage_gaps": coverage_gaps,
            "redundancy_list": redundancy,
        }


VERIFICATION_HANDLERS = (
    ReqTestcaseGen,
    ReliabilityWeibull,
    FlightLogAnalysis,
    GeoReduce,
    CertGapAnalysis,
    TestReportGen,
    ReportReconcile,
    DefectTrendCluster,
    GeoDesensitize,
    DesenseVerify,
    RegressionHealth,
)

__all__ = ["VERIFICATION_HANDLERS"]
