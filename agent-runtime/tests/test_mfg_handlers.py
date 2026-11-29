"""Unit tests for the 55 executable 大型科技制造企业 domain handlers.

Every handler is exercised against domain-specific synthetic inputs; assertions
cover the deterministic algorithms, artifact emission and safety constraints.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any

import pytest

from domain_handlers.mfg import (
    DOMAIN_HANDLERS,
    HANDLER_NAMES,
    US_COVERAGE,
)
from domain_handlers.mfg.contracts import StepDef, StepType
from domain_handlers.mfg.support import (
    DomainHandler,
    DomainInputError,
    as_dict,
    as_float,
    as_int,
    as_list,
    as_records,
    as_text,
    cluster_records,
    count_by,
    cpk,
    emit,
    encode_payload,
    jaccard,
    linear_forecast,
    maybe_tool,
    md_table,
    mean,
    narrative,
    normalize_log,
    numeric_series,
    percentile,
    pick,
    redact_text,
    relative_drift,
    resolve_inputs,
    resolve_value,
    risk_band,
    stdev,
    to_csv,
    to_markdown,
    token_set,
    validate_required,
)


class FakeArtifacts:
    def __init__(self) -> None:
        self.put_calls: list[tuple[str, bytes]] = []

    async def put(self, name: str, data: bytes) -> str:
        self.put_calls.append((name, data))
        return f"memory://artifacts/{name}"


class FakeLLM:
    async def complete(self, prompt: str, system: str | None = None, **_: Any) -> dict[str, Any]:
        return {
            "text": json.dumps({"summary": "llm summary", "recommendations": ["review"]}),
            "usage": {"total_tokens": 7},
        }

    async def chat(self, messages: list[dict[str, str]], **_: Any) -> dict[str, Any]:
        return {
            "choices": [{"message": {"content": json.dumps({"summary": "llm summary"})}}],
            "usage": {"total_tokens": 7},
        }


@dataclass
class FakeContext:
    params: dict[str, Any] = field(default_factory=dict)
    artifacts: FakeArtifacts = field(default_factory=FakeArtifacts)
    llm: FakeLLM = field(default_factory=FakeLLM)
    resolved_context: dict[str, Any] = field(default_factory=dict)
    logger: logging.Logger = field(default_factory=lambda: logging.getLogger("test.mfg"))
    drained: bool = False

    def should_drain(self) -> bool:
        return self.drained


def run_handler(
    name: str,
    inputs: dict[str, Any],
    outputs: list[str] | None = None,
    *,
    params: dict[str, Any] | None = None,
    drained: bool = False,
):
    handler = DOMAIN_HANDLERS[name]
    step = StepDef(
        id="step",
        type=StepType.DOMAIN,
        uses=name,
        inputs=inputs,
        outputs=list(outputs or []),
    )
    ctx = FakeContext(params=params or {}, drained=drained)
    result = asyncio.run(handler.execute(step, ctx))
    return result, ctx


def payloads(ctx: FakeContext) -> dict[str, bytes]:
    return {name: data for name, data in ctx.artifacts.put_calls}


def text(ctx: FakeContext, name: str) -> str:
    return payloads(ctx)[name].decode("utf-8")


def as_json(ctx: FakeContext, name: str) -> Any:
    return json.loads(text(ctx, name))


# ---------------------------------------------------------------------------
# registry contract
# ---------------------------------------------------------------------------
def test_handler_registry_has_exactly_55_unique_handlers() -> None:
    assert len(HANDLER_NAMES) == 55
    assert len(DOMAIN_HANDLERS) == 55
    assert len(set(HANDLER_NAMES)) == 55


def test_handler_us_coverage_union_is_301_to_369() -> None:
    assert {f"US-{number}" for number in range(301, 370)} == US_COVERAGE


def test_every_handler_declares_contract_metadata() -> None:
    for name, handler in DOMAIN_HANDLERS.items():
        assert handler.name == name
        assert handler.us
        assert handler.description
        assert callable(handler.execute)


def test_drain_returns_preempted_without_execution() -> None:
    result, ctx = run_handler(
        "misra_check_patch", {"workdir": {"findings": []}}, ["report.json"], drained=True
    )
    assert result.status == "preempted"
    assert ctx.artifacts.put_calls == []


def test_missing_required_input_raises() -> None:
    with pytest.raises(DomainInputError, match="workdir"):
        run_handler("misra_check_patch", {}, ["report.json"])


# ---------------------------------------------------------------------------
# 1..5 software
# ---------------------------------------------------------------------------
def test_misra_check_patch_grades_and_builds_patch() -> None:
    workdir = {
        "files": ["a.c"],
        "findings": [
            {"rule": "MISRA-10.1", "severity": "blocker", "file": "a.c", "line": 1, "fix": "int32_t v;"},
            {"rule": "MISRA-17.7", "severity": "minor", "file": "a.c", "line": 2},
        ],
    }
    result, ctx = run_handler(
        "misra_check_patch",
        {"workdir": workdir, "rules": ["misra_c2012"], "image": "img@sha256:abc"},
        ["report.json", "coverage.json", "fix.patch"],
    )
    report = as_json(ctx, "report.json")
    assert report["blocked"] is True
    assert report["summary"] == {"blocker": 1, "minor": 1}
    assert "int32_t v;" in text(ctx, "fix.patch")
    assert as_json(ctx, "coverage.json")["auto_fixable"] == 1
    assert result.tokens_used >= 0


def test_traceability_matrix_aspice_and_iso() -> None:
    inputs = {
        "req": [{"id": "REQ-1", "asil": "C"}, {"id": "REQ-3", "asil": "D"}],
        "code": [{"id": "C1", "requirement_id": "REQ-1"}],
        "test": [{"id": "T1", "requirement_id": "REQ-1"}],
        "standard": "aspice",
    }
    _, ctx = run_handler("traceability_matrix", inputs, ["trace-matrix.xlsx", "gaps.md"])
    assert "REQ-3" in text(ctx, "gaps.md")
    assert "orphan" in text(ctx, "gaps.md")
    _, ctx_iso = run_handler(
        "traceability_matrix", {**inputs, "standard": "iso26262"}, ["trace-matrix.xlsx", "gaps.md"]
    )
    assert "ISO 26262" in text(ctx_iso, "gaps.md")


def test_branch_diff_matrix_semantic_ignores_comment_only_change() -> None:
    workdir = {
        "variants": [
            {"branch": "main", "key": "torque_cmd", "dimension": "interface_sig", "value": "100"},
            {"branch": "dev", "key": "torque_cmd", "dimension": "interface_sig", "value": "120"},
            {"branch": "main", "key": "flag", "dimension": "config_item", "value": "on"},
            {"branch": "dev", "key": "flag", "dimension": "config_item", "value": "on", "comment": "note"},
        ]
    }
    _, ctx = run_handler(
        "branch_diff_matrix",
        {"workdir": workdir, "dimensions": ["interface_sig", "config_item"], "mode": "semantic"},
        ["impact-matrix.csv", "per-model-summary.json"],
    )
    summary = as_json(ctx, "per-model-summary.json")
    assert summary["changed"] == 1
    assert summary["safety_review"] == ["torque_cmd"]
    assert "torque_cmd" in text(ctx, "impact-matrix.csv")


def test_event_log_cluster_ota_redacts_vin() -> None:
    logs = [
        {"code": "E1", "message": "mount failed VIN1HGCM82633A004352", "version": "v1", "vin": "1HGCM82633A004352"},
        {"code": "E1", "message": "mount failed VIN1HGCM82633A004353", "version": "v1", "vin": "1HGCM82633A004353"},
    ]
    _, ctx = run_handler(
        "event_log_cluster",
        {"profile": "ota", "logs": logs, "min_size": 2},
        ["clusters.json", "samples.json"],
    )
    clusters = as_json(ctx, "clusters.json")["clusters"]
    assert len(clusters) == 1
    assert clusters[0]["size"] == 2
    assert "1HGCM" not in json.dumps(as_json(ctx, "samples.json"))


def test_event_log_cluster_siem_maps_attack_and_downgrades_pentest() -> None:
    alerts = [
        {"rule": "auth", "message": "brute force login", "source_ip": "1.2.3.4", "user": "u1"},
        {"rule": "auth", "message": "brute force login", "source_ip": "1.2.3.5", "user": "u2"},
    ]
    _, ctx = run_handler(
        "event_log_cluster",
        {"profile": "siem", "alerts": alerts, "pentest": [{"signature": "brute force login"}], "min_size": 2},
        ["soc-triage.md", "clusters.json"],
    )
    cluster = as_json(ctx, "clusters.json")["clusters"][0]
    assert "T1110" in cluster["attack"]
    assert cluster["severity"] == "low"
    assert "authorized" in text(ctx, "soc-triage.md")


def test_component_alternate_check_rejects_missing_certification() -> None:
    inputs = {
        "bom": [{"part": "P1", "safety": True}],
        "candidates": [
            {
                "part": "P1",
                "candidate": "ALT-1",
                "certifications": ["AEC-Q100", "AEC-Q101"],
                "electrical_match": True,
                "package_match": True,
                "temp_grade_match": True,
                "lifecycle": "active",
            },
            {
                "part": "P1",
                "candidate": "ALT-2",
                "certifications": ["AEC-Q100"],
                "electrical_match": True,
                "package_match": True,
                "temp_grade_match": True,
                "lifecycle": "active",
            },
        ],
        "certs": ["AEC-Q100", "AEC-Q101"],
        "dims": ["electrical", "package", "temp_grade", "certification"],
    }
    _, ctx = run_handler("component_alternate_check", inputs, ["alternate-report.xlsx"])
    report = text(ctx, "alternate-report.xlsx")
    assert "direct" in report
    assert "reject" in report
    assert "AEC-Q101" in report


# ---------------------------------------------------------------------------
# 6..9 hardware
# ---------------------------------------------------------------------------
def test_design_checklist_review_flags_derating_and_emc() -> None:
    inputs = {
        "netlist": [
            {"ref": "R1", "stress": 8.0, "rated": 10.0, "category": "safety"},
            {"ref": "C1", "stress": 4.0, "rated": 10.0, "category": "signal"},
        ],
        "derating": {"R1": 0.6, "default": 0.8},
        "emc": {"checks": [{"id": "EMC-1", "status": "fail", "clause": "CISPR 25"}]},
    }
    _, ctx = run_handler(
        "design_checklist_review", inputs, ["design-review.md", "checklist.json"]
    )
    checklist = as_json(ctx, "checklist.json")
    assert checklist["counts"]["derating_fail"] == 1
    assert checklist["counts"]["emc_fail"] == 1
    assert "R1" in text(ctx, "design-review.md")


def test_ecn_impact_analysis_bom_parent_chain() -> None:
    inputs = {
        "mode": "bom",
        "ecn": [{"id": "ECN-1", "part": "P2", "type": "physical"}],
        "bom": [
            {"part": "P1", "model": "M1", "factory": "F1"},
            {"part": "P2", "parent": "P1", "tooling": "T1", "factory": "F1", "model": "M1"},
        ],
        "drawings": [{"id": "D1", "part": "P2"}],
    }
    _, ctx = run_handler("ecn_impact_analysis", inputs, ["ecn-impact.xlsx"])
    report = text(ctx, "ecn-impact.xlsx")
    assert "P2" in report and "P1" in report
    assert "T1" in report


def test_ecn_impact_analysis_manual_mode() -> None:
    inputs = {
        "mode": "manual",
        "ecn": [{"id": "ECN-2", "part": "P1", "section": "S1", "description": "note"}],
        "manual": [
            {"section": "S1", "title": "Brake", "text": "warning"},
            {"section": "S2", "title": "Spare", "text": "part P1"},
        ],
        "drawings": [{"part": "P1"}],
    }
    _, ctx = run_handler(
        "ecn_impact_analysis", inputs, ["manual-diff.md", "affected-sections.json"]
    )
    affected = as_json(ctx, "affected-sections.json")["affected"]
    assert affected
    assert any(item["safety_warning"] for item in affected)


def test_dmu_interference_summary_ranked_top_n() -> None:
    inputs = {
        "dmu": [
            {"assembly": "A1", "component": "C1", "interference": 3.0, "severity": "high"},
            {"assembly": "A2", "component": "C2", "interference": 1.0, "severity": "low"},
        ],
        "top_n": 1,
    }
    _, ctx = run_handler("dmu_interference_summary", inputs, ["interference-summary.md"])
    md = text(ctx, "interference-summary.md")
    assert "A1" in md
    assert "A2" not in md.split("## 排查顺序")[-1]


# ---------------------------------------------------------------------------
# 10..12 process
# ---------------------------------------------------------------------------
def test_process_doc_consistency_blocks_version_mismatch() -> None:
    inputs = {
        "pfmea": [{"process": "OP10", "control": "visual", "characteristic": "CC1", "version": "1.0"}],
        "cp": [{"process": "OP10", "control": "gauge", "characteristic": "CC1", "version": "2.0"}],
        "wi": [{"process": "OP10", "control": "visual", "version": "1.0"}],
        "processes": ["OP10", "OP20"],
        "version_guard": True,
    }
    _, ctx = run_handler("process_doc_consistency", inputs, ["consistency-gaps.xlsx"])
    report = text(ctx, "consistency-gaps.xlsx")
    assert "version_mismatch" in report
    assert "block" in report
    assert "missing_control_plan" in report


def test_pfmea_draft_reuses_history_with_confidence() -> None:
    history = [
        {"process": "OP10", "failure_mode": "crack", "severity": 8, "source": "8D-1"},
        {"process": "OP10", "failure_mode": "crack", "severity": 7, "source": "8D-2"},
    ]
    _, ctx = run_handler(
        "pfmea_draft",
        {"history": history, "min_conf": 0.5, "process_types": ["OP10", "OP20"]},
        ["pfmea-draft.xlsx"],
    )
    draft = text(ctx, "pfmea-draft.xlsx")
    assert "crack" in draft
    assert "no_history_reuse" in draft
    assert "pending_process_and_quality_review" in draft


def test_process_statistics_review_window_stats() -> None:
    inputs = {
        "mode": "window",
        "stats": [
            {"param": "P1", "values": [1, 1, 9, 9], "lsl": 0, "usl": 10, "factory": "F1"},
        ],
        "params": ["P1"],
        "drift_weeks": 4,
    }
    _, ctx = run_handler(
        "process_statistics_review", inputs, ["parameter-window.md"]
    )
    md = text(ctx, "parameter-window.md")
    assert "P1" in md
    assert "drift" in md
    assert "warning" in md


def test_process_statistics_review_spc_safety_stop() -> None:
    alerts = [
        {"line": "L1", "param": "P1", "shift": "A", "code": "SPC-1", "safety": True},
        {"line": "L1", "param": "P1", "shift": "A", "code": "SPC-1"},
    ]
    _, ctx = run_handler(
        "process_statistics_review",
        {"mode": "spc", "alerts": alerts, "shifts": [], "min_size": 2},
        ["spc-review.md", "clusters.json"],
    )
    payload = as_json(ctx, "clusters.json")
    assert payload["safety_stop_lines"] == ["L1"]
    assert payload["clusters"]


# ---------------------------------------------------------------------------
# 13..17 testing
# ---------------------------------------------------------------------------
def test_report_extract_dvpv_keeps_sequence_and_retest() -> None:
    docs = [
        {"id": "R2", "sequence": 2, "verdict": "fail", "retest": True},
        {"id": "R1", "sequence": 1, "verdict": "pass"},
    ]
    _, ctx = run_handler(
        "report_extract",
        {"schema": "dvpv", "docs": docs, "keep_sequence": True},
        ["test-summary.xlsx", "per-report.json"],
    )
    reports = as_json(ctx, "per-report.json")["reports"]
    assert [report["report"] for report in reports] == ["R1", "R2"]
    assert reports[1]["retest"] is True


def test_report_extract_aecq_single_trend_artifact() -> None:
    docs = [{"id": "R1", "device_family": "FAM1", "test_type": "HTOL", "duration_h": 1000}]
    result, ctx = run_handler(
        "report_extract",
        {"schema": "aecq", "docs": docs},
        ["reliability-trend.xlsx"],
    )
    assert len(result.artifacts) == 1
    assert "FAM1" in text(ctx, "reliability-trend.xlsx")


def test_testcase_draft_generates_positive_and_negative_cases() -> None:
    inputs = {
        "req": [{"id": "REQ-1", "text": "limit torque", "asil": "C"}],
        "diff": [{"requirement_id": "REQ-1", "file": "torque.c"}],
        "level": "system",
        "n": 2,
        "asil": True,
    }
    _, ctx = run_handler(
        "testcase_draft", inputs, ["testcases.md", "coverage-map.csv"]
    )
    md = text(ctx, "testcases.md")
    assert "TC-REQ-1-POS-1" in md
    assert "TC-REQ-1-NEG-1" in md
    assert "torque.c" in text(ctx, "coverage-map.csv")


def test_map_diff_report_threshold_exceeded() -> None:
    inputs = {
        "diff": [
            {"module": "M1", "parameter": "torque_limit", "a": 100, "b": 120},
            {"module": "M1", "parameter": "gain", "a": 1.0, "b": 1.05},
        ],
        "a2l": [{"parameter": "torque_limit", "unit": "Nm"}],
        "thresholds": {"torque_limit": 10, "default": 0.1},
    }
    _, ctx = run_handler(
        "map_diff_report", inputs, ["cal-diff.md", "diff.csv", "stats.json"]
    )
    stats = as_json(ctx, "stats.json")["modules"]["M1"]
    assert stats["changes"] == 2
    assert stats["exceeded"] == 1
    assert stats["max_abs_delta"] == 20


def test_condition_slice_report_restricted() -> None:
    inputs = {
        "session": {
            "restricted": True,
            "version": "v1",
            "samples": [
                {"event": "accel", "speed": 30, "ts": "2026-11-01T01:00:00Z"},
                {"event": "climb", "speed": 20, "ts": "2026-11-01T02:00:00Z"},
            ],
        },
        "events": ["accel", "climb"],
        "version": "v1",
        "stats": ["speed"],
    }
    _, ctx = run_handler(
        "condition_slice_report", inputs, ["cal-report.md", "slice-index.json"]
    )
    slices = as_json(ctx, "slice-index.json")["slices"]
    assert [item["event"] for item in slices] == ["accel", "climb"]
    assert slices[0]["stats"]["speed"] == 30.0
    assert slices[0]["restricted"] is True


def test_hara_draft_three_scenarios_and_asil() -> None:
    inputs = {
        "arch": [{"function": "torque_control"}],
        "hara": [
            {
                "id": "HARA-1",
                "function": "torque_control",
                "severity": 3,
                "exposure": 3,
                "controllability": 2,
            }
        ],
        "incidents": [{"id": "INC-1", "function": "torque_control"}],
        "functions": ["torque_control"],
    }
    _, ctx = run_handler(
        "hara_draft", inputs, ["hara-candidates.xlsx", "safety-case-draft.md"]
    )
    rows = text(ctx, "hara-candidates.xlsx").strip().splitlines()
    assert len(rows) >= 4
    assert "D" in text(ctx, "hara-candidates.xlsx")
    assert "HARA_review_required" in text(ctx, "hara-candidates.xlsx")


def test_nvh_report_gen_flags_missing_background() -> None:
    inputs = {
        "data": [
            {"measurement_point": "MP1", "band": "road_noise", "level": 70, "threshold": 65, "background_present": True},
            {"measurement_point": "MP1", "band": "wind_noise", "level": 60, "threshold": 65, "background_present": False},
        ],
        "bands": ["road_noise", "wind_noise"],
    }
    _, ctx = run_handler(
        "nvh_report_gen", inputs, ["nvh-report.pptx", "issues.csv"]
    )
    issues = text(ctx, "issues.csv")
    assert "peak" in issues
    assert "missing background" in issues


# ---------------------------------------------------------------------------
# 18..23 CAE/IP
# ---------------------------------------------------------------------------
def test_benchmark_matrix_nvh_filters_unlicensed_sources() -> None:
    inputs = {
        "profile": "nvh",
        "competitors": [
            {"id": "OK", "condition": "idle", "value": 60, "source_license": True},
            {"id": "BAD", "condition": "idle", "value": 50, "source_license": False},
        ],
        "internal": [{"condition": "idle", "value": 61}],
        "conditions": ["idle"],
        "percentiles": [5, 50, 95],
        "license_filter": True,
    }
    _, ctx = run_handler(
        "benchmark_matrix", inputs, ["benchmark.xlsx", "targets.md"]
    )
    assert "60" in text(ctx, "benchmark.xlsx")
    assert "BAD" in text(ctx, "targets.md")


def test_benchmark_matrix_product_and_restricted_cases() -> None:
    product = {
        "profile": "product",
        "competitors": [
            {"dimension": "power", "value": 300, "source_license": True},
            {"dimension": "power", "value": 280, "source_license": True},
        ],
        "internal": [{"dimension": "power", "value": 290}],
        "dimensions": ["power"],
    }
    _, ctx = run_handler(
        "benchmark_matrix", product, ["benchmark.xlsx", "config-options.json"]
    )
    assert "power" in text(ctx, "benchmark.xlsx")
    assert as_json(ctx, "config-options.json")["options"]
    lightweight = {
        "profile": "lightweight_case",
        "cases": [
            {"id": "C1", "scope": "project", "benefit": 1.0},
            {"id": "C2", "scope": "bu", "benefit": 2.0},
        ],
        "scope": "project",
    }
    _, ctx_lw = run_handler("benchmark_matrix", lightweight, ["case-reuse.xlsx"])
    assert "C1" in text(ctx_lw, "case-reuse.xlsx")
    assert "restricted_cases" in text(ctx_lw, "case-reuse.xlsx")


def test_cae_postprocess_delta_and_corrupt_failure() -> None:
    inputs = {
        "files": [{"path": "res1", "metrics": {"intrusion": 120.0}}],
        "baseline": {"intrusion": 100.0},
        "metrics": ["intrusion"],
    }
    _, ctx = run_handler("cae_postprocess", inputs, ["cae-report.pptx", "metrics.json"])
    metric = as_json(ctx, "metrics.json")["metrics"][0]
    assert metric["delta"] == 20.0
    with pytest.raises(DomainInputError, match="corrupt"):
        run_handler(
            "cae_postprocess",
            {
                "files": [{"path": "bad", "status": "corrupt"}],
                "metrics": ["intrusion"],
                "fail_fast": True,
            },
            ["cae-report.pptx", "metrics.json"],
        )
    result, ctx_ok = run_handler(
        "cae_postprocess",
        {
            "files": [{"path": "bad", "status": "corrupt"}],
            "metrics": ["intrusion"],
            "fail_fast": False,
        },
        ["cae-report.pptx", "metrics.json"],
    )
    assert result.status == "succeeded"
    assert as_json(ctx_ok, "metrics.json")["corrupt"] == ["bad"]


def test_model_quality_check_blocks_fatal_model() -> None:
    inputs = {
        "models": [
            {"id": "M1", "mesh_quality": 0.1, "materials": ["steel", "missing_alloy"]},
            {"id": "M2", "mesh_quality": 0.8, "materials": ["steel"]},
        ],
        "matlib": [{"name": "steel"}],
        "categories": ["mesh_quality", "material_missing", "boundary_anomaly"],
    }
    _, ctx = run_handler("model_quality_check", inputs, ["model-check.md"])
    md = text(ctx, "model-check.md")
    assert "M1" in md
    assert "missing_alloy" in md
    assert "true" in md.lower()


def test_patent_disclosure_draft_ranks_prior_art() -> None:
    inputs = {
        "scheme": {
            "title": "microchannel cooling plate",
            "problem": "hot spot",
            "solution": "microchannel cooling plate",
            "features": ["microchannel"],
        },
        "patents": [
            {"id": "PAT-1", "title": "microchannel cooling plate", "claims": ["microchannel cooling plate"]},
            {"id": "PAT-2", "title": "battery tray", "claims": ["tray"]},
        ],
        "top_k": 2,
        "sections": ["技术问题", "技术方案", "实施例", "权利要求草案"],
    }
    _, ctx = run_handler(
        "patent_disclosure_draft", inputs, ["disclosure-draft.md", "prior-art.xlsx"]
    )
    rows = text(ctx, "prior-art.xlsx").strip().splitlines()
    assert "PAT-1" in rows[1]
    assert "技术方案" in text(ctx, "disclosure-draft.md")


def test_oa_response_draft_flags_broadening() -> None:
    inputs = {
        "oa": {"points": [{"id": "O1", "text": "权利要求不清楚"}]},
        "app": {
            "claims": [
                {"id": "C1", "text": "一种冷却板", "narrowing_feature": "微通道"},
                {"id": "C2", "text": "一种冷却板", "broadens": True},
            ]
        },
        "comparison": [{"id": "D1"}],
        "amend_scope": "no_broadening",
    }
    _, ctx = run_handler(
        "oa_response_draft", inputs, ["oa-response-draft.md", "claim-amendments.md"]
    )
    assert "C2" in text(ctx, "oa-response-draft.md")
    assert "before" in text(ctx, "claim-amendments.md")
    assert "微通道" in text(ctx, "claim-amendments.md")


def test_fto_analysis_expired_patent_not_high_risk() -> None:
    inputs = {
        "features": [
            {"id": "F1", "text": "microchannel cooling plate"},
            {"id": "F2", "text": "battery tray"},
        ],
        "patents": [
            {"id": "PAT-1", "title": "microchannel cooling plate", "status": "active", "markets": ["CN"]},
            {"id": "PAT-2", "title": "battery tray", "status": "expired", "markets": ["CN"]},
        ],
        "markets": ["CN"],
        "legal": True,
    }
    _, ctx = run_handler("fto_analysis", inputs, ["fto-report.xlsx", "risk-memo.md"])
    report = text(ctx, "fto-report.xlsx")
    assert "PAT-1" in report and "high" in report
    memo = text(ctx, "risk-memo.md")
    assert "PAT-1" in memo


# ---------------------------------------------------------------------------
# 24..28 battery/semiconductor
# ---------------------------------------------------------------------------
def test_multilingual_draft_translates_and_flags_terms() -> None:
    inputs = {
        "source": {"sections": [{"id": "S1", "text": "torque warning applies"}]},
        "glossary": {
            "terms": [
                {
                    "term": "torque",
                    "definition": "rotational force",
                    "translation": {"en": "torque", "de": "Drehmoment"},
                }
            ]
        },
        "template": "",
        "languages": ["en", "de"],
    }
    _, ctx = run_handler(
        "multilingual_draft", inputs, ["drafts/", "terminology-issues.csv"]
    )
    draft = as_json(ctx, "drafts/")
    assert draft["languages"] == ["en", "de"]
    assert draft["drafts"]["de"][0]["text"].startswith("Drehmoment")
    assert "warning_template_missing" in text(ctx, "terminology-issues.csv")


def test_bom_consistency_check_finds_all_three_classes() -> None:
    inputs = {
        "bom": [{"part": "P1", "safety": True}, {"part": "P2"}],
        "catalog": [
            {"part": "P1", "status": "active", "drawing": "D1", "safety": True},
            {"part": "P3", "status": "obsolete", "replacement": "P4"},
        ],
        "drawings": [{"part": "P1", "drawing": "D2"}],
    }
    _, ctx = run_handler("bom_consistency_check", inputs, ["bom-spare-gap.xlsx"])
    report = text(ctx, "bom-spare-gap.xlsx")
    assert "missing_spare" in report
    assert "redundant_spare" in report
    assert "drawing_mismatch" in report


def test_experiment_data_clean_flags_outlier_and_missing_process() -> None:
    inputs = {
        "raw": [
            {"batch": "B1", "formula": "F1", "capacity": 100, "process_temp": 80},
            {"batch": "B2", "formula": "F1", "capacity": 101, "process_temp": 80},
            {"batch": "B3", "formula": "F1", "capacity": 102, "process_temp": 80},
            {"batch": "B4", "formula": "F1", "capacity": 500, "process_temp": 80},
            {"batch": "B5", "formula": "F2", "capacity": 90},
        ],
        "metrics": ["capacity"],
        "no_interp": True,
    }
    _, ctx = run_handler(
        "experiment_data_clean", inputs, ["formula-compare.xlsx", "quality-flags.json"]
    )
    flags = as_json(ctx, "quality-flags.json")["flags"]
    assert any(flag["issue"] == "outlier" for flag in flags)
    assert any(flag["issue"] == "missing_process_parameter" for flag in flags)


def test_fa_report_gen_minimum_root_causes_and_safety_review() -> None:
    inputs = {
        "records": [
            {"id": "S1", "safety": True, "process": "OP10", "material": "M1"},
            {"id": "S2", "design": "rev-B"},
        ],
        "min_rc": 3,
    }
    _, ctx = run_handler(
        "fa_report_gen", inputs, ["fa-report.md", "root-cause-candidates.csv"]
    )
    rows = text(ctx, "root-cause-candidates.csv").strip().splitlines()
    assert len(rows) >= 7
    assert "three_party" in text(ctx, "root-cause-candidates.csv")
    assert "不判定责任" in text(ctx, "fa-report.md")


def test_drc_dft_triage_waives_known_rule_and_reviews_vectors() -> None:
    inputs = {
        "drc": [
            {"rule": "R1", "region": "A", "severity": "high", "count": 3},
            {"rule": "R2", "region": "B", "severity": "major", "count": 1},
        ],
        "vectors": [{"id": "V1", "coverage": 0.8, "faults": 2}],
        "waivers": [{"rule": "R2", "region": "B"}],
        "top_n": 10,
    }
    _, ctx = run_handler(
        "drc_dft_triage", inputs, ["drc-triage.md", "vector-review.csv"]
    )
    md = text(ctx, "drc-triage.md")
    assert "waived" in md
    assert "V1" in text(ctx, "vector-review.csv")
    assert "review" in text(ctx, "vector-review.csv")


# ---------------------------------------------------------------------------
# 29..31 planning
# ---------------------------------------------------------------------------
def test_production_planning_scenario_and_insert() -> None:
    scenario = {
        "mode": "scenario",
        "orders": [{"id": "O1", "qty": 100, "due": 5, "factory": "F1", "cost": 10, "material": "M1"}],
        "capacity": [{"factory": "F1", "hours": 100, "maintenance": 10}],
        "materials": [{"id": "M1", "available": 0}],
        "horizon": 30,
        "scenario_set": ["delivery_first"],
    }
    _, ctx = run_handler("production_planning", scenario, ["plan-scenarios.xlsx"])
    plan = text(ctx, "plan-scenarios.xlsx")
    assert "high" in plan
    assert "90" in plan
    insert = {
        "mode": "insert",
        "order": {"id": "O9", "qty": 100, "material": "M1", "available_hours": 100},
        "schedule": [{"id": "O0", "hours": 5}],
        "inventory": [{"part": "M1", "qty": 5, "safety": 10}],
        "eta": [{"part": "M1", "eta_days": 7}],
    }
    _, ctx_insert = run_handler(
        "production_planning", insert, ["insert-order-impact.md"]
    )
    md = text(ctx_insert, "insert-order-impact.md")
    assert "needs_adjustment" in md
    assert "split_order" in md


def test_quote_normalize_compare_currency_and_anomaly() -> None:
    inputs = {
        "quotes": [
            {"supplier": "S1", "part": "P1", "price": 5, "currency": "USD"},
            {"supplier": "S2", "part": "P1", "price": 100, "currency": "CNY"},
            {"supplier": "S3", "part": "P2", "price": 10, "currency": "CNY"},
        ],
        "items": [{"part": "P1", "authorized": True}, {"part": "P2", "authorized": False}],
        "currency": "CNY",
        "tax": "tax_included",
        "anomaly": 0.3,
    }
    _, ctx = run_handler(
        "quote_normalize_compare", inputs, ["quote-matrix.xlsx", "anomalies.json"]
    )
    matrix = text(ctx, "quote-matrix.xlsx")
    assert "36.0" in matrix
    anomalies = as_json(ctx, "anomalies.json")["anomalies"]
    assert anomalies and anomalies[0]["action"] == "cost_review_not_recommendation"
    assert "unauthorized" in matrix


def test_contract_deviation_review_supplier_and_legal() -> None:
    inputs = {
        "profile": "supplier",
        "contracts": [
            {
                "id": "CT1",
                "clauses": {
                    "payment": "30 days",
                    "warranty": "12 months",
                    "liability": "unlimited",
                    "ip": "supplier",
                    "dispute": "arbitration",
                },
            }
        ],
        "framework": {
            "clauses": {
                "payment": "60 days",
                "warranty": "24 months",
                "liability": "capped",
                "ip": "customer",
                "dispute": "court",
            }
        },
        "history": [{"delivery_delay_days": 12}],
        "risk": [{"risk": "financial", "level": "high"}],
    }
    _, ctx = run_handler(
        "contract_deviation_review", inputs, ["contract-risk.md"]
    )
    md = text(ctx, "contract-risk.md")
    assert "unlimited" in md
    assert "high" in md
    _, ctx_legal = run_handler(
        "contract_deviation_review",
        {**inputs, "profile": "legal", "template": inputs["framework"]},
        ["contract-deviation.xlsx"],
    )
    assert "liability" in text(ctx_legal, "contract-deviation.xlsx")


# ---------------------------------------------------------------------------
# 32..37 quality
# ---------------------------------------------------------------------------
def test_ppap_check_blocks_version_mismatch_and_reports_states() -> None:
    inputs = {
        "pack": [
            {"doc": "PFMEA", "version": "1.0", "signed": True},
            {"doc": "Control Plan", "version": "2.0", "signed": False},
            {"doc": "PSW", "version": "1.0", "signed": True},
        ],
        "requirements": [{"id": "R1"}],
        "level": 3,
    }
    _, ctx = run_handler("ppap_check", inputs, ["ppap-gaps.xlsx", "signoff-status.json"])
    signoff = as_json(ctx, "signoff-status.json")
    assert signoff["version_mismatch"] is True
    assert signoff["blocked"] is True
    assert signoff["counts"]["missing"] > 0
    assert "unsigned" in text(ctx, "ppap-gaps.xlsx")


def test_eight_d_draft_stage_limit_and_similar_cases() -> None:
    inputs = {
        "complaint": {"id": "CM1", "description": "brake noise", "owner": "qe-1"},
        "trace": [{"batch": "B1", "supplier": "S1"}],
        "history": [
            {
                "id": "8D-1",
                "root_cause": "fixture wear",
                "actions": "replace fixture",
                "effectiveness": 0.9,
            }
        ],
        "stage_limit": 4,
    }
    _, ctx = run_handler("eight_d_draft", inputs, ["8d-draft.md", "similar-cases.xlsx"])
    md = text(ctx, "8d-draft.md")
    assert "D1" in md and "D4" in md
    assert "fixture wear" in md
    assert "8D-1" in text(ctx, "similar-cases.xlsx")


def test_equipment_oee_analysis_mtbf_mttr_and_repeat_fault() -> None:
    inputs = {
        "wo": [
            {"asset": "M1", "fault": "bearing", "downtime_min": 60},
            {"asset": "M1", "fault": "bearing", "downtime_min": 30},
        ],
        "downtime": [{"asset": "M1", "minutes": 90}],
        "iot": [{"asset": "M1", "operating_hours": 700}],
        "loss_model": "six_loss",
    }
    _, ctx = run_handler(
        "equipment_oee_analysis", inputs, ["oee-loss.md", "maintenance-priority.csv"]
    )
    priority = text(ctx, "maintenance-priority.csv")
    assert "root_cause_investigation" in priority
    assert "bearing" in priority
    assert "六大损失" in text(ctx, "oee-loss.md")


def test_spare_forecast_risk_and_tooling_life() -> None:
    inputs = {
        "consumption": [{"part": "P1", "monthly": [10, 12, 14], "factory": "F1"}],
        "inventory": [{"part": "P1", "qty": 10, "safety": 5}],
        "tooling": [{"id": "T1", "uses": 900, "life": 1000, "monthly_use": 50}],
        "horizon": 3,
    }
    _, ctx = run_handler(
        "spare_forecast", inputs, ["spare-forecast.xlsx", "tooling-life.md"]
    )
    forecast = text(ctx, "spare-forecast.xlsx")
    assert "high" in forecast
    assert "36" in forecast
    assert "months_to_replacement" in text(ctx, "tooling-life.md")


def test_hazard_classification_stale_regulation_pauses() -> None:
    inputs = {
        "hazards": [
            {"id": "H1", "category": "electrical", "severity": 4, "likelihood": 4},
            {"id": "H2", "category": "fire", "severity": 3, "likelihood": 2},
        ],
        "regs": [
            {"id": "R1", "category": "electrical", "effective": "2024-01-01", "clause": "5.1"},
            {"id": "R2", "category": "fire", "effective": "2015-01-01", "clause": "3.2"},
        ],
        "freshness": True,
        "matrix": "risk-matrix-v2",
    }
    _, ctx = run_handler("hazard_classification", inputs, ["hazard-classification.xlsx"])
    report = text(ctx, "hazard-classification.xlsx")
    assert "high" in report
    assert "paused_due_to_stale_regulation" in report


def test_carbon_accounting_scopes_and_gaps() -> None:
    inputs = {
        "energy": [
            {"factory": "F1", "scope": "scope1", "kwh": 1000, "factor": 0.5},
            {"factory": "F1", "scope": "scope2", "kwh": 2000, "factor": 0.4},
            {"factory": "F2", "scope": "scope1", "kwh": 1000, "factor": 0.0},
        ],
        "logistics": [{"factory": "F1", "km": 100, "factor": 0.1}],
        "procurement": [{"factory": "F1", "spend": 1000, "factor": 0.2}],
        "scopes": ["scope1", "scope2", "scope3"],
    }
    _, ctx = run_handler(
        "carbon_accounting", inputs, ["carbon-accounting.xlsx", "data-gaps.md"]
    )
    assert "1.51" in text(ctx, "carbon-accounting.xlsx")
    assert "missing emission factor" in text(ctx, "data-gaps.md")


# ---------------------------------------------------------------------------
# 38..45 manufacturing IT
# ---------------------------------------------------------------------------
def test_traceability_chain_check_broken_link_and_factory_scope() -> None:
    inputs = {
        "stats": [
            {"batch": "B1", "factory": "F1", "vin": "V1", "links": ["receiving", "line", "vin"]},
            {"batch": "B2", "factory": "F1", "vin": "V2", "links": ["receiving", "line"]},
            {"batch": "B3", "factory": "F2", "vin": "V3", "links": []},
        ],
        "sample_top_n": 10,
    }
    _, ctx = run_handler(
        "traceability_chain_check",
        inputs,
        ["trace-gaps.xlsx"],
        params={"factories": ["F1"]},
    )
    report = text(ctx, "trace-gaps.xlsx")
    assert "B2" in report and "vin" in report
    assert "B3" not in report


def test_data_quality_rules_generates_and_trials_rules() -> None:
    inputs = {
        "specs": [
            {
                "table": "T1",
                "columns": [
                    {"name": "id", "nullable": False, "unique": True, "timestamp": False},
                    {"name": "status", "nullable": False, "enum": ["ok", "bad"]},
                ],
            }
        ],
        "samples": [
            {"table": "T1", "rows": [{"id": "1", "status": "ok"}, {"id": "1", "status": "other"}]}
        ],
        "types": ["completeness", "uniqueness", "enum"],
    }
    _, ctx = run_handler("data_quality_rules", inputs, ["dq-report.xlsx", "rules.yaml"])
    report = text(ctx, "dq-report.xlsx")
    assert "unique" in report and "enum" in report
    assert "rules:" in text(ctx, "rules.yaml")


def test_inventory_reconcile_difference_and_replenishment() -> None:
    inputs = {
        "inv": [{"warehouse": "W1", "part": "P1", "qty": 20, "safety": 30, "packaging": "box"}],
        "cons": [{"warehouse": "W1", "part": "P1", "qty": 10}],
        "arrivals": [{"warehouse": "W1", "part": "P1", "qty": 25}],
    }
    _, ctx = run_handler("inventory_reconcile", inputs, ["inventory-gap.xlsx"])
    report = text(ctx, "inventory-gap.xlsx")
    assert "5.0" in report
    assert "20.0" in report
    assert "True" in report


def test_customs_precheck_hs_suspicion_and_origin_certificate() -> None:
    inputs = {
        "declarations": [
            {
                "id": "DEC1",
                "order": "O1",
                "amount": 100,
                "currency": "USD",
                "origin": "CN",
                "hs_code": "8501",
                "country": "US",
            }
        ],
        "orders": [{"id": "O1", "amount": 100}],
        "shipments": [{"id": "SH1", "order": "O1", "country": "US"}],
        "countries": ["US"],
    }
    _, ctx = run_handler("customs_precheck", inputs, ["customs-precheck.md"])
    md = text(ctx, "customs-precheck.md")
    assert "hs_suspicion" in md
    assert "origin_certificate_missing" in md


def test_line_balance_analysis_bottleneck_and_staffing() -> None:
    inputs = {
        "times": [
            {"line": "L1", "process": "OP10", "seconds": [10, 12, 11]},
            {"line": "L1", "process": "OP20", "seconds": [20, 21, 22]},
        ],
        "takt": 60,
        "stability": 0.2,
    }
    _, ctx = run_handler(
        "line_balance_analysis", inputs, ["line-balance.xlsx", "bottleneck.md"]
    )
    report = text(ctx, "line-balance.xlsx")
    assert "0.7619" in report
    assert "1" in report
    assert "OP20" in text(ctx, "bottleneck.md")


def test_layout_optimization_fire_code_is_mandatory() -> None:
    inputs = {
        "layout": {
            "stations": [{"id": "ST1", "area_m2": 100}],
            "aisles": [{"id": "A1", "width_m": 1.0}],
        },
        "wip": [{"line": "L1", "wip": 20}],
        "logistics": [{"from": "ST1", "to": "ST2", "distance_m": 50}],
        "fire_code": {"min_aisle_m": 1.5},
    }
    _, ctx = run_handler("layout_optimization", inputs, ["layout-options.md"])
    md = text(ctx, "layout-options.md")
    assert all(option in md for option in ("as_is", "compact", "flow"))
    assert "fire_aisle_violation" in md
    assert "A1" in md


def test_supplier_audit_report_48h_containment() -> None:
    inputs = {
        "checklist": [
            {"id": "CHK-1", "status": "pass"},
            {"id": "CHK-2", "status": "major", "safety": True, "evidence": "photo-1"},
        ],
        "records": [],
        "photos": [{"id": "photo-1"}],
    }
    _, ctx = run_handler(
        "supplier_audit_report", inputs, ["audit-report.md", "ncr-list.xlsx"]
    )
    ncr = text(ctx, "ncr-list.xlsx")
    assert "48h" in ncr
    assert "CHK-2" in ncr


def test_incoming_quality_trend_ranking_and_claim_gate() -> None:
    inputs = {
        "incoming": [
            {"supplier": "S1", "lot": "L1", "qty": 100, "defects": 2, "month": "2026-01"},
            {"supplier": "S1", "lot": "L2", "qty": 100, "defects": 8, "month": "2026-02"},
        ],
        "defects": [{"supplier": "S1", "lot": "L2", "defect": "scratch", "count": 8, "line_stop_min": 30}],
        "batches": [{"supplier": "S1", "lot": "L1"}],
        "months": 6,
        "claim_threshold": 0.8,
    }
    _, ctx = run_handler(
        "incoming_quality_trend", inputs, ["incoming-trend.xlsx", "claim-evidence.md"]
    )
    evidence = text(ctx, "claim-evidence.md")
    assert "scratch" in evidence
    assert "not_recommended_reason" in evidence
    assert "0.4" in evidence


# ---------------------------------------------------------------------------
# 46..49 finance/HR
# ---------------------------------------------------------------------------
def test_cost_analysis_breakdown_and_reduction() -> None:
    breakdown = {
        "mode": "breakdown",
        "model": "M1",
        "bom": [
            {"part": "P1", "material": 10, "labor": 2, "manufacturing": 1, "logistics": 0.5, "factory": "F1"},
            {"part": "P1", "material": 10, "labor": 4, "manufacturing": 1, "logistics": 0.5, "factory": "F2"},
        ],
        "labor": [{"factory": "F1", "rate": 30}, {"factory": "F2", "rate": 40}],
    }
    _, ctx = run_handler(
        "cost_analysis", breakdown, ["cost-breakdown.xlsx", "plant-diff.md"]
    )
    report = text(ctx, "cost-breakdown.xlsx")
    assert "F1" in report and "F2" in report
    assert "labor_rate" in report
    reduction = {
        "mode": "reduction",
        "bom": [{"part": "P1", "cost": 12.0}],
        "quotes": [{"part": "P1", "price": 12.0}],
        "should_cost": {"P1": 8.0},
        "top_n": 5,
    }
    _, ctx_reduction = run_handler("cost_analysis", reduction, ["cost-reduction.xlsx"])
    assert "4.0" in text(ctx_reduction, "cost-reduction.xlsx")


def test_fpna_analysis_scenario_and_variance() -> None:
    scenario = {
        "mode": "scenario",
        "actuals": [{"month": "2026-01", "revenue": 100, "cost": 80, "expense": 10}],
        "assumptions": {"revenue_growth": 0.05, "cost_growth": 0.03},
        "horizon": 3,
    }
    _, ctx = run_handler(
        "fpna_analysis", scenario, ["budget-scenarios.xlsx"], params={"scenarios": ["base", "optimistic"]}
    )
    assert "optimistic" in text(ctx, "budget-scenarios.xlsx")
    variance = {
        "mode": "variance",
        "actuals": [{"month": "2026-01", "revenue": 110, "cost": 85, "expense": 11, "volume": 110}],
        "budget": [{"month": "2026-01", "revenue": 95, "cost": 78, "expense": 9, "volume": 95}],
        "volume": [{"month": "2026-01", "volume": 95}],
        "bu": "BU1",
        "period": "2026-01",
    }
    _, ctx_variance = run_handler(
        "fpna_analysis", variance, ["monthly-analysis.md", "variance.xlsx"]
    )
    assert "volume_effect" in text(ctx_variance, "variance.xlsx")
    assert "price_effect" in text(ctx_variance, "variance.xlsx")


def test_resume_screen_ranks_and_keeps_insufficient_info() -> None:
    inputs = {
        "resumes": [
            {"id": "R1", "skills": ["python", "c"], "years": 5},
            {"id": "R2", "skills": ["python"], "years": 2},
            {"id": "R3"},
        ],
        "jobs": [{"id": "J1", "skills": ["python"], "min_years": 3}],
        "human_confirm": True,
    }
    _, ctx = run_handler(
        "resume_screen", inputs, ["shortlist.xlsx", "match-reasons.json"]
    )
    reasons = as_json(ctx, "match-reasons.json")["matches"]
    assert reasons[0]["candidate"] == "R1"
    assert reasons[-1]["reason"] == "insufficient_information_human_review"
    assert reasons[-1]["override_required"] is True


def test_comp_band_analysis_k_anonymity_and_inversion() -> None:
    inputs = {
        "comp": [
            {"grade": "G1", "region": "CN", "salary": 100000},
            {"grade": "G1", "region": "CN", "salary": 105000},
            {"grade": "G1", "region": "CN", "salary": 110000},
            {"grade": "G1", "region": "CN", "salary": 115000},
            {"grade": "G1", "region": "CN", "salary": 120000},
            {"grade": "G2", "region": "CN", "salary": 60000},
            {"grade": "G2", "region": "CN", "salary": 61000},
            {"grade": "G2", "region": "CN", "salary": 62000},
            {"grade": "G2", "region": "CN", "salary": 63000},
            {"grade": "G2", "region": "CN", "salary": 64000},
            {"grade": "G3", "region": "CN", "salary": 50000},
        ],
        "benchmark": [{"grade": "G1", "region": "CN", "p50": 108000}],
        "regions": ["CN"],
        "k_min": 5,
    }
    _, ctx = run_handler("comp_band_analysis", inputs, ["comp-band.xlsx", "anomaly.json"])
    anomaly = as_json(ctx, "anomaly.json")
    assert anomaly["suppressed"][0]["grade"] == "G3"
    assert anomaly["inversions"]
    assert "G3" not in text(ctx, "comp-band.xlsx")


# ---------------------------------------------------------------------------
# 50..55 security/audit/knowledge
# ---------------------------------------------------------------------------
def test_export_control_review_classify_and_deemed() -> None:
    classify = {
        "mode": "classify",
        "items": [
            {"id": "I1", "description": "encryption software"},
            {"id": "I2", "description": "mechanical bracket"},
        ],
        "countries": ["CN"],
        "end_user": [{"sanctioned": False}],
    }
    _, ctx = run_handler("export_control_review", classify, ["ec-screening.xlsx"])
    report = text(ctx, "ec-screening.xlsx")
    assert "5A002" in report
    assert "license_required" in report
    assert "accessible" in report
    blocked = {
        **classify,
        "countries": ["IR"],
        "end_user": [{"sanctioned": True}],
    }
    _, ctx_blocked = run_handler("export_control_review", blocked, ["ec-screening.xlsx"])
    assert "blocked" in text(ctx_blocked, "ec-screening.xlsx")
    deemed = {
        "mode": "deemed",
        "positions": [{"role": "designer", "access": "source_code"}],
        "permissions": [],
        "data_types": ["technical"],
        "rule": "deemed-export-rule",
    }
    _, ctx_deemed = run_handler(
        "export_control_review",
        deemed,
        ["deemed-export.md"],
        params={"countries": ["CN", "IR"]},
    )
    md = text(ctx_deemed, "deemed-export.md")
    assert "license_required" in md
    assert "prohibited" in md


def test_permission_audit_overprivileged_unused_and_unlabeled() -> None:
    inputs = {
        "policies": [
            {"system": "SAP", "principal": "u1", "role": "admin", "last_used_days": 120, "active": True},
            {"system": "SAP", "principal": "u2", "role": "viewer", "last_used_days": 2, "active": True},
        ],
        "assets": [{"system": "SAP", "id": "A1", "confidential": True}],
        "labels": [],
    }
    _, ctx = run_handler("permission_audit", inputs, ["permission-audit.xlsx"])
    report = text(ctx, "permission-audit.xlsx")
    assert "overprivileged" in report
    assert "unused_90d" in report
    assert "classify_asset" in report


def test_pmo_reporting_risk_and_weekly() -> None:
    risk = {
        "mode": "risk",
        "projects": [
            {"id": "P1", "gate": "G3", "planned": "2026-11-01", "actual": "2026-11-15"},
            {"id": "P2", "gate": "G2", "planned": "2026-11-10", "actual": "2026-11-10"},
        ],
        "deps": [{"from": "P1", "to": "P2"}],
        "top_n": 10,
    }
    _, ctx = run_handler("pmo_reporting", risk, ["program-risk.xlsx"])
    report = text(ctx, "program-risk.xlsx")
    assert "14" in report
    assert "high_risk" in report
    weekly = {
        "mode": "weekly",
        "weekly": [{"project": "P1", "progress": 0.5, "quality": 0.8, "cost": 0.9}],
        "qms": [{"project": "P1", "issues": 2}],
        "plm": [{"project": "P1", "deliverables": 5}],
        "bu": "BU1",
        "period": "2026-W47",
    }
    _, ctx_weekly = run_handler(
        "pmo_reporting", weekly, ["weekly-report.pptx", "gate-pack.md"]
    )
    md = text(ctx_weekly, "gate-pack.md")
    for page in ("进度", "质量", "成本", "风险"):
        assert page in md


def test_audit_sampling_collusion_and_related_parties() -> None:
    inputs = {
        "packages": [{"id": "PK1", "bidders": ["S1", "S2"]}],
        "tenders": [
            {"package": "PK1", "supplier": "S1", "price": 100},
            {"package": "PK1", "supplier": "S2", "price": 100.5},
        ],
        "registry": [
            {"company": "S1", "shareholders": ["S2"], "people": ["p1"]},
            {"company": "S2", "shareholders": [], "people": ["p1"]},
        ],
        "rate": 1.0,
    }
    _, ctx = run_handler("audit_sampling", inputs, ["audit-leads.xlsx"])
    report = text(ctx, "audit-leads.xlsx")
    assert "high" in report
    assert "collusion_suspicion" in report
    assert "lead_only_requires_auditor_verification" in report


def test_expense_anomaly_detects_duplicate_over_limit_and_split() -> None:
    inputs = {
        "expenses": [
            {"id": "E1", "amount": 6000, "date": "2026-01-01", "employee": "u1", "invoice": "INV1"},
            {"id": "E2", "amount": 3000, "date": "2026-01-01", "employee": "u1", "invoice": "INV1"},
            {"id": "E3", "amount": 100, "date": "2026-01-02", "employee": "u2", "invoice": "INV2"},
            {"id": "E4", "amount": 200, "date": "2026-01-03", "employee": "u3", "invoice": "INVX"},
        ],
        "invoices": [{"id": "INV1", "amount": 9000}, {"id": "INV2", "amount": 100}],
        "approvals": [{"id": "E1", "status": "approved"}, {"id": "E3", "status": "approved"}],
        "period": "2026-01",
    }
    _, ctx = run_handler("expense_anomaly", inputs, ["expense-anomaly.xlsx"])
    report = text(ctx, "expense-anomaly.xlsx")
    assert "duplicate_invoice" in report
    assert "over_limit" in report
    assert "split_purchase" in report
    assert "missing_invoice" in report
    employee_codes = {row.split(",")[1] for row in report.splitlines()[1:]}
    assert "u1" not in employee_codes


def test_standard_terminology_check_all_issue_classes() -> None:
    inputs = {
        "standards": [
            {"id": "STD1", "title": "torque specification", "version": "1"},
            {"id": "STD1", "title": "torque specification", "version": "2"},
        ],
        "glossary": {
            "terms": [
                {"term": "torque", "definition": "rotational force", "version": "1"},
                {"term": "torque", "definition": "tightening force", "version": "2"},
                {"term": "moment", "definition": "rotational force", "version": "1"},
            ]
        },
        "threshold": 0.85,
    }
    _, ctx = run_handler(
        "standard_terminology_check",
        inputs,
        ["terminology-issues.xlsx", "duplicate-cases.md"],
    )
    report = text(ctx, "terminology-issues.xlsx")
    assert "polysemy" in report
    assert "synonym" in report
    assert "version_conflict" in report
    assert "STD1" in text(ctx, "duplicate-cases.md")


# ---------------------------------------------------------------------------
# support layer: coercion, statistics, serialization, context resolution
# ---------------------------------------------------------------------------
def test_record_coercion_helpers() -> None:
    assert as_records(None) == []
    assert as_records({"records": [{"a": 1}]}) == [{"a": 1}]
    assert as_records({"rows": [{"a": 1}]}) == [{"a": 1}]
    assert as_records('[{"a": 1}]') == [{"a": 1}]
    assert as_records(7) == [{"value": 7}]
    assert as_records({"a": 1}) == [{"a": 1}]
    assert as_records(({"a": 1}, {"b": 2})) == [{"a": 1}, {"b": 2}]
    assert as_dict('{"a": 1}') == {"a": 1}
    assert as_dict("not-json") == {}
    assert as_dict([1, 2]) == {}
    assert as_list(None) == []
    assert as_list((1, 2)) == [1, 2]
    assert as_list({"a": 1}) == [1]
    assert as_list("x") == ["x"]
    assert "a" in as_text({"a": 1})
    assert as_text(None) == ""
    assert pick({"a": None, "b": 2}, "a", "b") == 2
    assert pick({"a": None}, "a", default="d") == "d"
    assert as_float("3,000") == 3000.0
    assert as_float("bad", 2.5) == 2.5
    assert as_float(True) == 1.0
    assert as_int("4.9") == 4
    assert as_int("bad", 9) == 9
    assert as_int(True) == 1
    assert numeric_series({"values": [1, "2", "x"]}) == [1.0, 2.0, 0.0]
    assert numeric_series([1, 2]) == [1.0, 2.0]
    assert numeric_series({"no": "data"}) == []


def test_statistics_helpers() -> None:
    assert mean([1, 2, 3]) == 2
    assert mean([]) == 0
    assert stdev([1]) == 0
    assert stdev([1, 3]) == pytest.approx(1.4142, rel=1e-3)
    assert percentile([], 50) == 0
    assert percentile([5], 50) == 5
    assert percentile([1, 2], 50) == 1.5
    assert percentile([1, 2, 3], 100) == 3
    assert cpk([1, 2, 3], 0, 5) is not None
    assert cpk([1, 1], 0, 5) is None
    assert cpk([1, 2], 5, 0) is None
    assert relative_drift([1, 1]) == 0
    assert relative_drift([1, 1, 2, 2]) == 1.0
    assert linear_forecast([], 3) == 0
    assert linear_forecast([5], 2) == 10
    assert linear_forecast([1, 2, 3], 2) == 9
    assert risk_band(0.7, 0.6, 0.35) == "high"
    assert risk_band(0.4, 0.6, 0.35) == "medium"
    assert risk_band(0.1, 0.6, 0.35) == "low"


def test_text_and_clustering_helpers() -> None:
    assert "<vin>" in redact_text("VIN1HGCM82633A004352")
    assert "<vin>" in normalize_log("VIN1HGCM82633A004352")
    assert token_set("Hello world") == {"hello", "world"}
    assert jaccard("alpha beta", "beta gamma") == pytest.approx(1 / 3, rel=1e-3)
    assert jaccard("", "") == 0
    clusters = cluster_records(
        [{"code": "E1", "msg": "x"}, {"code": "E1", "msg": "y"}], ("code",), min_size=2
    )
    assert len(clusters) == 1 and clusters[0]["size"] == 2
    assert cluster_records([{"code": "E1"}], ("code",), min_size=3) == []


def test_serialization_helpers() -> None:
    assert to_csv([]).startswith("status")
    assert "a" in to_csv([{"a": [1, 2]}])
    assert "no rows" in md_table([])
    assert md_table([{"a": 1}]).startswith("| a |")
    assert to_markdown("Title", {"K": "v"}).startswith("# Title")
    assert to_markdown("Title", {"K": [{"a": 1}]}).startswith("# Title")
    assert encode_payload({"a": 1}).startswith(b"{")
    assert encode_payload("x") == b"x"
    assert encode_payload(b"x") == b"x"
    assert count_by([{"k": "a"}, {"k": "a"}, {"k": "b"}], "k") == [("a", 2), ("b", 1)]


def test_context_resolution_and_required_validation() -> None:
    class Ctx:
        params = {"x": 1, "nested": {"y": 2}}
        resolved_context = {}
        step_outputs = {"s1": {"a": 2, "b.c": 3}}

    ctx = Ctx()
    assert resolve_value("${x}", ctx) == 1
    assert resolve_value("${missing}", ctx) == "${missing}"
    assert resolve_value("s1.a", ctx) == 2
    assert resolve_value("s1.b.c", ctx) == 3
    assert resolve_value("unknown.a", ctx) == "unknown.a"
    assert resolve_value(["${x}", {"y": "s1.a"}], ctx) == [1, {"y": 2}]
    step = StepDef(
        id="s2",
        type=StepType.DOMAIN,
        uses="misra_check_patch",
        inputs={"a": "${x}", "b": "s1.a", "c": 3},
        outputs=[],
    )
    assert resolve_inputs(step, ctx) == {"a": 1, "b": 2, "c": 3}
    validate_required({"a": 1}, ("a",), "h")
    with pytest.raises(DomainInputError, match="missing"):
        validate_required({"a": None}, ("a",), "h")
    with pytest.raises(DomainInputError, match="missing"):
        validate_required({}, ("a",), "h")


def test_narrative_falls_back_without_llm_and_on_bad_payloads() -> None:
    class NoLLM:
        pass

    class BadJsonLLM:
        async def complete(self, prompt: str, system: str | None = None, **_: Any):
            return {"text": "not-json", "usage": {"total_tokens": 3}}

    class BadSchemaLLM:
        async def complete(self, prompt: str, system: str | None = None, **_: Any):
            return {"text": json.dumps({"wrong": 1}), "usage": {"total_tokens": 4}}

    fallback = {"summary": "fallback"}
    note, tokens = asyncio.run(
        narrative(FakeContext(llm=None), system="s", user="u", fallback=fallback)
    )
    assert note == fallback and tokens == 0
    note, tokens = asyncio.run(
        narrative(FakeContext(llm=BadJsonLLM()), system="s", user="u", fallback=fallback)
    )
    assert note == fallback and tokens == 3
    note, tokens = asyncio.run(
        narrative(FakeContext(llm=BadSchemaLLM()), system="s", user="u", fallback=fallback)
    )
    assert note == fallback and tokens == 4


def test_maybe_tool_reads_rows_and_degrades_on_failure() -> None:
    class GoodMcp:
        async def call(self, server, tool, arguments):
            return {"rows": [{"rule": "MISRA-1"}]}

    class BadMcp:
        async def call(self, server, tool, arguments):
            raise RuntimeError("gateway down")

    class Ctx:
        def __init__(self, mcp):
            self.mcp = mcp

    assert asyncio.run(maybe_tool(Ctx(GoodMcp()), "ci", "misra_lint")) == [
        {"rule": "MISRA-1"}
    ]
    assert asyncio.run(maybe_tool(Ctx(BadMcp()), "ci", "misra_lint")) == []
    assert asyncio.run(maybe_tool(Ctx(None), "ci", "misra_lint")) == []


def test_narrative_uses_runtime_llm_chat_contract() -> None:
    class Usage:
        total_tokens = 8

    class Response:
        content = json.dumps({"summary": "runtime"})
        usage = Usage()

    class RuntimeLLM:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, str, dict[str, Any]]] = []

        async def chat(self, messages, model, **kwargs):
            self.calls.append((messages, model, kwargs))
            return Response()

    llm = RuntimeLLM()
    note, tokens = asyncio.run(
        narrative(
            FakeContext(llm=llm, params={"model_alias": "alias-1"}),
            system="system",
            user="user",
            fallback={"summary": "fallback"},
        )
    )
    assert note == {"summary": "runtime"}
    assert tokens == 8
    assert llm.calls[0][1] == "alias-1"
    assert llm.calls[0][2]["response_format"] == {"type": "json_object"}


def test_emit_supports_sync_sink_mapping_and_missing_sink() -> None:
    class MappingSink:
        def put(self, name: str, data: bytes):
            return {"uri": f"mapped://{name}", "size": len(data)}

    class Ctx:
        def __init__(self, sink):
            self.artifacts = sink

    ref = asyncio.run(emit(Ctx(MappingSink()), "a.json", {"x": 1}))
    assert ref.uri == "mapped://a.json"
    ref = asyncio.run(emit(Ctx(None), "b.txt", "hello"))
    assert ref.uri == "memory://artifacts/b.txt"
    assert ref.size == 5


def test_domain_handler_base_rejects_non_domain_step_and_emits_outputs() -> None:
    class Dummy(DomainHandler):
        name = "dummy"
        us = ("US-301",)
        required = ("x",)

        async def run(self, inputs, ctx, step):
            return [("out.json", {"ok": True})], 5

    step = StepDef(
        id="s1",
        type=StepType.DOMAIN,
        uses="dummy",
        inputs={"x": 1},
        outputs=["out.json"],
    )
    result = asyncio.run(Dummy().execute(step, FakeContext()))
    assert result.status == "succeeded"
    assert result.outputs["out.json"] == "memory://artifacts/out.json"
    assert result.tokens_used == 5
    assert "out.json" in result.artifacts
    shared_step = StepDef(id="s1", type=StepType.LLM_INFER, inputs={}, outputs=[])
    with pytest.raises(DomainInputError, match="expected a domain step"):
        asyncio.run(Dummy().execute(shared_step, FakeContext()))