"""Test-support harness: fake params, local contexts and a fake DAG executor.

This module is deliberately inside the 大型科技制造企业 boundary so the 66 definitions can be
exercised end-to-end before the shared engine lands.  It executes the same
StepHandler contract the real engine uses, with deterministic fake common steps.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any

from .base import LocalContext, StepResult
from .helpers import crypto_hash, sha256_json
from .schema import StepDef, WorkflowDef

# ---------------------------------------------------------------------------
# Eventual consistency of the deterministic fake values is intentional: handlers
# must tolerate minimal metadata, never require raw binary content.
# ---------------------------------------------------------------------------

_SAMPLE: dict[str, Any] = {
    "ref_manifest": {"refs": [{"id": "w1", "sha256": "a" * 64, "computed_sha256": "a" * 64}]},
    "verified_refs": [{"id": "w1", "sha256": "a" * 64}],
    "eval_sets": [{"id": "d1", "version": "v1"}],
    "metrics": ["mAP", "recall"],
    "matrix_jsonl": [
        {"weight_id": "w1", "dataset_id": "d1", "mAP": 0.8, "recall": 0.7, "status": "OK"}
    ],
    "datasets": [{"id": "d1"}],
    "baseline_traj": {"id": "base"},
    "workspace": {"path": "/workspace", "files": {}, "configs": {}, "paths": []},
    "eval_rows": [{"sample_id": "s1", "scene": "night", "error": "miss"}],
    "sample_index": {"samples": [{"sample_id": "s1", "scene": "night"}]},
    "max_clusters": 12,
    "min_cluster_size": 5,
    "scenarios": ["scene-a", "scene-b"],
    "sim_results_jsonl": [{"scenario": "scene-a", "status": "OK"}],
    "plant_model": {"id": "plant"},
    "param_grid": {"kp": [0.1, 1.0], "kd": [0.1, 1.0]},
    "tune_results_jsonl": [
        {
            "id": "t1",
            "kp": 0.1,
            "kd": 0.1,
            "status": "STABLE",
            "settle_time": 1.2,
            "overshoot": 5.0,
            "gain_margin": 12.0,
            "phase_margin": 50.0,
        }
    ],
    "neighborhood": 3,
    "config_paths": ["train.yaml"],
    "code_paths": ["train.py"],
    "mr_diff": {"files": [{"path": "train.py", "diff": "+x = 1"}]},
    "changed_files": ["train.py"],
    "weight_paths": ["weights.bin"],
    "mr_ref": {"repo": "git.internal/a", "mr_id": 1},
    "register_map": {"registers": {"0x10": {"min": 0, "max": 255}}},
    "rules": ["range", "barrier"],
    "bucket_manifest": {"objects": [{"key": "w1.bin", "sha256": "a" * 64}]},
    "shard_prefixes": [""],
    "registry_rows": [{"path": "w1.bin", "sha256": "a" * 64}],
    "weight_meta": {"id": "w1", "sha256": "a" * 64},
    "schemes": [{"name": "int8"}],
    "target_npu": "npu-x",
    "scheme_results_jsonl": [
        {"scheme": "int8", "acc_drop": 1.0, "latency_ms": 5.0, "memory_mb": 10.0}
    ],
    "source_text": "invention disclosure",
    "metrics_rows": [{"metric": "recall", "value": 0.8}],
    "draft_md": "Draft based on supplied metrics, no fabricated values.",
    "repo_manifests": [{"repo": "r1", "deps": []}],
    "scan_rules": ["unregistered_reuse"],
    "notes": {"points": ["method"]},
    "dataset_schema": {"fields": ["image", "label"]},
    "sample_refs": [{"id": "s1"}],
    "error_types": ["miss", "mislabel"],
    "sample_size": 100,
    "qc_jsonl": [{"sample_id": "s1", "error": "miss", "annotator": "a1"}],
    "dataset_manifest": {"datasets": [{"id": "d1", "samples": 10}]},
    "dedup": {"exact": True, "near": True, "threshold": 0.9},
    "sensitive": ["face", "plate"],
    "dedup_pairs_jsonl": [],
    "sensitive_hits_jsonl": [{"dataset": "d1", "type": "face", "count": 1}],
    "authorization_labels": [],
    "toolchain_meta": {"version": "gcc-13", "available": True},
    "boards": [{"id": "b1"}],
    "build_results_jsonl": [{"board": "b1", "status": "OK", "violations": []}],
    "logs": {"boards": {"b1": "log"}},
    "baseline": {"violations": []},
    "iface_spec": {"functions": ["init"]},
    "framework": "ceedling",
    "min_cases": 8,
    "trace": {"tasks": [{"name": "main", "stack_used": 512, "stack_size": 1024}]},
    "map_file": {"symbols": {"main": 4096}},
    "stack_margin_threshold": 15.0,
    "bin_meta": {
        "old": {"sha256": "a" * 64, "size": 1000},
        "new": {"sha256": "b" * 64, "size": 1200},
    },
    "device_meta": [{"id": "dev1"}],
    "power_cut_points": [10, 50, 90],
    "diff_pkg": {"size": 800, "old_size": 1000, "compression_ratio": 0.8},
    "upgrade_logs": [{"device": "dev1", "status": "OK"}],
    "rollback_logs": [{"device": "dev1", "status": "OK"}],
    "constraints": {"clock_mhz": 200},
    "target_part": "xcu250",
    "license_state": {"available": 1, "wait_minutes": 0},
    "spec_sections": [{"id": "ch1", "states": ["IDLE", "CONNECT", "ERROR"]}],
    "state_machine": {"transitions": [["IDLE", "CONNECT"], ["CONNECT", "ERROR"]]},
    "min_exception_transitions": 2,
    "violations": [{"file": "a.c", "rule": "R1"}],
    "patches_jsonl": [{"file": "a.c", "patch": "..."}],
    "dump_meta": [{"id": "d1", "signal": "SIGSEGV", "frames": ["a", "b"]}],
    "symbols": {"symbols": {"a": "main"}},
    "cluster_threshold": 0.85,
    "header_diff": {"functions": [{"name": "foo", "change": "signature"}]},
    "chips": ["A"],
    "configs": ["debug"],
    "matrix_cells": [{"chip": "A", "board": "b1", "config": "debug"}],
    "sign": True,
    "power_spec": {"modes": ["sleep", "wake"]},
    "gpio_def": {"pins": [{"name": "EN", "mode": "out"}]},
    "modes": ["sleep", "wake"],
    "pkg_meta": {"package": "app.apk", "min_sdk": 24},
    "device_matrix": [{"model": "phone"}],
    "min_os_versions": {"android": 24},
    "param_sets": [{"id": "p1"}],
    "sample_manifest": {"samples": [{"id": "s1"}]},
    "metrics_jsonl": [{"param_set": "p1", "noise": 0.01, "psnr": 30.0}],
    "noise_regression_threshold": 0.03,
    "contract_inputs": {"old": {}, "new": {}},
    "deps": [{"name": "lib", "version": "1"}],
    "vuln_db": {"version": "2026"},
    "scanners": ["sast"],
    "release_meta": {"versions": ["1.0"]},
    "crash_rows": [{"id": "c1", "stack": "x"}],
    "api_diff": {"interfaces": [{"name": "connect", "changed": True}]},
    "doc_tree": {"files": ["docs/api.md"]},
    "languages": ["zh", "en"],
    "require_examples": True,
    "policy": {"allowed": ["MIT"]},
    "keys_jsonl": [{"key": "home.title"}],
    "result_rows": [{"suite": "s1", "status": "failed"}],
    "log_refs": ["ci://log1"],
    "flake_threshold": 0.05,
    "model_manifest": [{"id": "part1", "min_wall_mm": 0.6, "draft_deg": 0.5}],
    "processes": ["cnc"],
    "min_wall_mm": 1.0,
    "pcb_meta": {"board": "b1", "layers": 12},
    "capability": {"min_spacing_mm": 0.1},
    "layers": 12,
    "case_inputs": [{"id": "c1", "ambient_c": 45}],
    "cad_ref": {"id": "cad1"},
    "measurement_rows": [{"batch": "b1", "mtf50": 0.8}],
    "batch_meta": [{"id": "b1"}],
    "consistency_threshold": 0.05,
    "project_meta": {"id": "rf1"},
    "targets": {"freq_mhz": 2400},
    "bom_rows": [{"part": "R1", "vendor": "Acme"}],
    "rule_set": {"version": "2026", "rules": ["rohs"]},
    "check": ["export_control", "rohs"],
    "issue_rows": [{"id": "i1", "station": "SMT", "issue": "solder"}],
    "defect_rows": [{"id": "x1", "station": "SMT", "type": "solder"}],
    "bom_structure": {"items": [{"part": "R1", "qty": 1}]},
    "change_history": [{"change": "v2"}],
    "change_description": "replace R1",
    "doc_refs": [{"id": "wi1"}],
    "template_inputs": {"stage": "EVT", "history": []},
    "dimensions": ["electrical", "thermal"],
    "classified": False,
    "lifecycle_rows": [{"part": "R1", "status": "EOL"}],
    "lead_time_threshold_weeks": 26,
    "requirements": [{"id": "r1", "text": "auto return"}],
    "history_cases": [{"id": "c1", "requirement": "r1"}],
    "life_rows": [{"hours": 100}, {"hours": 200}, {"hours": 300}],
    "confidence": 0.9,
    "distribution": "weibull",
    "acceleration_model": "arrhenius",
    "log_manifest": [
        {
            "id": "f1",
            "samples": [
                {"t": 0, "lat": 30.0, "lon": 120.0, "pitch": 0.0, "voltage": 12.0},
                {"t": 1, "lat": 31.0, "lon": 121.0, "pitch": 40.0, "voltage": 10.0},
            ],
        }
    ],
    "detect": ["attitude", "power", "gps_jump", "crash_precursor"],
    "anomaly_jsonl": [{"kind": "gps_jump", "flight": "f1", "geo": "30.1,120.1"}],
    "geo_precision": "grid_100m",
    "standard_rows": [{"standard": "CE", "requirement": "emc"}],
    "evidence_rows": [{"standard": "CE", "evidence": "emc-report"}],
    "test_rows": [{"case": "c1", "status": "passed"}],
    "environment_info": {"os": "linux"},
    "template": "standard_test_report",
    "report_json": {"executed": 1, "passed": 1, "failed": 0, "not_run": 0},
    "requirement_map": {"r1": ["c1"]},
    "defect_query": {"project": "p1"},
    "versions": ["1.0"],
    "risk_threshold": 0.1,
    "field_manifest": [{"id": "vid1", "frames": 50, "lat": 30.123456, "lon": 120.654321}],
    "restricted_areas": {"areas": [{"name": "base", "bbox": [30, 120, 31, 121]}]},
    "desensitized_manifest": [{"id": "vid1", "lat_grid": "30.1", "lon_grid": "120.7"}],
    "evidence_json": {"version": "1", "time": "now", "operator": "system", "sha256": "a" * 64},
    "cases": [{"id": "c1", "requirement": "r1"}],
    "history": [{"case": "c1", "runs": 10, "failures": 0}],
    "redundancy_threshold": 0.85,
    "disclosure": {"text": "auto return method"},
    "patent_candidates": [{"id": "p1", "title": "auto return", "claims": ["auto return"]}],
    "top_k": 20,
    "features": [{"id": "f1", "claim": "auto return"}],
    "patents": [{"id": "p1", "claims": ["auto return"], "active": True}],
    "jurisdiction_filter": {"US": "active_only"},
    "doc_texts": [{"id": "d1", "text": "hello"}],
    "glossary": {"hello": "你好"},
    "structure": {"sections": ["intro"]},
    "target_languages": ["zh"],
    "master_doc": {"sections": [{"id": "c1", "text": "intro"}]},
    "models": ["m1"],
    "milestones": [{"id": "m1", "due": "2026-12-01"}],
    "tickets": [{"id": "t1", "status": "open"}],
    "dependencies": [{"from": "m1", "to": "m2"}],
    "risk_windows_days": 30,
    "iam_rows": [{"uid": "u1", "status": "active", "repos": ["r1"]}],
    "repo_permissions": {"r1": {"required_role": "read", "public": False}},
    "dlp_events": [{"id": "e1", "action": "upload", "classification": "L3", "sha256": "a" * 64}],
    "siem_events": [],
    "fingerprints": [{"sha256": "a" * 64}],
    "spec": {"categories": ["car", "person"]},
    "annotator_profiles": [{"uid": "u1", "skills": ["lidar"], "quality": 0.9}],
    "quality_history": {"u1": []},
    "skill_requirements": {"required_skill": "lidar"},
    "quality_weight": 0.6,
    "query_text": "thermal",
    "candidate_docs": [{"id": "k1", "acl": [], "text": "thermal lesson"}],
    "allowed_projects": [],
    "suppliers": [{"name": "Acme"}],
    "vendors": [{"name": "Beta"}],
    "oss_deps": [{"name": "libx"}],
    "control_lists": {"version": "2026-11", "entities": ["Acme"]},
    "tenant_policy": {"node_pool": "classified"},
    "workload_ref": {"id": "eval-1"},
    "dual_approval_token": {"token": "t", "approvers": ["a", "b"]},
    "isolation_proof": {
        "node_pool": "classified",
        "public_network": False,
        "kms_partition": "independent",
    },
    "repo_metadata": [{"name": "old", "last_commit_days": 400, "deps": [], "dependents": []}],
    "artifact_metadata": [],
    "ownership": {"old": "team-a"},
    "orphan_months": 12,
    "asset_graph_json": {"nodes": []},
    "orphan_candidates": [],
    "module_src": {"path": "module.c", "functions": ["init"]},
    "resource_paths": ["src/strings"],
    "repos": [{"url": "git.internal/team/repo.git", "ref": "main"}],
    "component_registry": {"id": "registry"},
    "issue_source": {"id": "pilot"},
    "mes_query": "station=SMT",
    "project_ids": ["p1"],
    "employee_snapshot_ref": {"id": "snap-1"},
    "annotators_ref": {"id": "profiles"},
    "batches": ["b1"],
    "flight_logs": [{"id": "f1"}],
    "field_data_refs": [{"id": "vid1"}],
    "restricted_areas_ref": {"id": "areas"},
    "target_classification": "internal",
    "case_lib_ref": {"id": "lib-1"},
    "execution_history_days": 180,
    "disclosure_points_uri": "s3://tidal-artifacts/t/t/invention.md",
    "keywords": ["auto", "return"],
    "target_markets": ["CE"],
    "standard_versions": {"CE": "2026"},
    "evidence_pack_ref": {"id": "evidence"},
    "suppliers_uri": "s3://tidal-artifacts/t/t/suppliers.csv",
    "bom_vendors_uris": ["s3://tidal-artifacts/t/t/vendors.csv"],
    "oss_dependencies_uri": "s3://tidal-artifacts/t/t/oss.json",
    "control_list_version": {"id": "2026-11"},
    "dual_approval_refs": ["u1", "u2"],
    "classified_project": "classified-1",
    "artifact_projects": ["proj-1"],
    "repositories": [{"url": "git.internal/team/repo.git", "ref": "main"}],
    "rtl_repo": {"url": "git.internal/fpga/rtl.git", "ref": "main"},
    "constraints_uri": "s3://tidal-artifacts/t/t/constraints.xdc",
    "license_pool": {"id": "pool"},
    "protocol_spec_uri": "s3://tidal-artifacts/t/t/protocol.md",
    "state_machine_ref": {"id": "sm"},
    "dump_uris": ["s3://tidal-artifacts/t/t/dump1.bin"],
    "symbol_ref": {"id": "symbols"},
    "snapshot_uri": "s3://tidal-artifacts/t/t/snapshot.tar",
    "register_map_ref": {"id": "mcu-map"},
    "trace_uri": "s3://tidal-artifacts/t/t/trace.etl",
    "map_uri": "s3://tidal-artifacts/t/t/fw.map",
    "old_bin": {"uri": "s3://tidal-artifacts/t/t/old.bin", "sha256": "a" * 64},
    "new_bin": {"uri": "s3://tidal-artifacts/t/t/new.bin", "sha256": "b" * 64},
    "devices": [{"id": "dev1"}],
    "module_src_uri": "s3://tidal-artifacts/t/t/module.c",
    "interface_spec_uri": "s3://tidal-artifacts/t/t/iface.md",
    "package_ref": {"uri": "s3://tidal-artifacts/t/t/app.apk", "sha256": "a" * 64},
    "dependency_manifest_uri": "s3://tidal-artifacts/t/t/deps.json",
    "license_policy": {"id": "policy"},
    "api_diff_uri": "s3://tidal-artifacts/t/t/api-diff.json",
    "doc_repo": {"url": "git.internal/docs/sdk.git", "ref": "main"},
    "glossary_uri": "s3://tidal-artifacts/t/t/glossary.csv",
    "master_manual_uri": "s3://tidal-artifacts/t/t/manual.md",
    "capability_matrix_ref": {"id": "cap"},
    "regions": ["CN"],
    "requirement_doc_uri": "s3://tidal-artifacts/t/t/reqs.md",
    "requirement_version": "v1",
    "history_case_lib": {"id": "case-lib"},
    "life_data_uri": "s3://tidal-artifacts/t/t/life.csv",
    "test_export_uri": "s3://tidal-artifacts/t/t/tests.csv",
    "defect_export_uri": "s3://tidal-artifacts/t/t/defects.csv",
    "output_formats": ["docx", "pdf", "json"],
    "cad_models": [{"id": "cad1"}],
    "test_data_uri": "s3://tidal-artifacts/t/t/optical.csv",
    "batch_ids": ["b1"],
    "bom_uri": "s3://tidal-artifacts/t/t/bom.csv",
    "compliance_rule_version": {"id": "rules-2026"},
    "project_ref": {"id": "rf-proj"},
    "bom_uris": ["s3://tidal-artifacts/t/t/bom.csv"],
    "lifecycle_lib_ref": {"id": "lifecycle"},
    "drawing_ref": {"id": "drawing-1"},
    "project_stage": "EVT",
    "product_type": "drone",
    "history_issue_lib": {"id": "issue-lib"},
    "pcb_project_ref": {"id": "pcb-1"},
    "fabrication_capability_ref": {"id": "cap-1"},
    "working_conditions": [{"id": "case-1", "ambient_c": 45}],
    "junction_limit_c": 125.0,
}


def _fallback_value(name: str) -> Any:
    if name.endswith("_jsonl"):
        return [{"id": f"{name}-1"}]
    if name.endswith("_json"):
        return {"id": f"{name}-1"}
    if name in {
        "metrics",
        "dimensions",
        "languages",
        "scan_rules",
        "scanners",
        "sensitive",
        "error_types",
        "detect",
        "modes",
        "processes",
        "keywords",
        "versions",
        "suite_refs",
        "project_ids",
        "target_markets",
        "output_formats",
    }:
        return ["default"]
    if name in {
        "gate",
        "gate_success_rate",
        "ate_threshold_pct",
        "acc_drop_limit",
        "consistency_threshold",
        "risk_threshold",
        "redundancy_threshold",
        "flake_threshold",
        "noise_regression_threshold",
        "stack_margin_threshold",
        "cluster_threshold",
        "min_wall_mm",
        "junction_limit_c",
        "confidence",
        "quality_weight",
    }:
        return 0.5
    if name in {
        "max_clusters",
        "min_cluster_size",
        "max_files",
        "sample_size",
        "min_cases",
        "min_exception_transitions",
        "neighborhood",
        "layers",
        "time_window_days",
        "time_window_hours",
        "results_window_days",
        "execution_history_days",
        "risk_windows_days",
        "lead_time_threshold_weeks",
        "orphan_months",
        "top_k",
        "max_concurrency",
    }:
        return 3
    if name in {
        "sign",
        "auto_fix_only",
        "classified",
        "include_docs",
        "annotator_stats",
        "require_examples",
        "mask_supplier",
        "include_ownership",
        "export_request",
        "block_on_l3",
        "preserve_structure",
        "search_patents",
        "generate_patch",
    }:
        return False
    if name in {"distribution", "geo_precision", "target_classification", "acceleration_model"}:
        return "default"
    return {"id": name, "items": [{"id": f"{name}-1"}]}


def sample_value(name: str) -> Any:
    if name in _SAMPLE:
        return copy.deepcopy(_SAMPLE[name])
    return _fallback_value(name)


def sample_inputs_for(handler: Any) -> dict[str, Any]:
    names = [*handler.required_inputs, *handler.example_inputs]
    for group in handler.required_any_of:
        names.append(group[0])
    return {name: sample_value(name) for name in names}


def _sample_scalar(item_type: str) -> Any:
    mapping: dict[str, Any] = {
        "str": "sample",
        "int": 1,
        "float": 0.5,
        "bool": False,
        "enum": "standard",
        "uid": "u-1",
        "date": "2026-11-22",
        "s3_uri": "s3://tidal-artifacts/tenant/task/input",
        "s3_prefix": "s3://tidal-artifacts/tenant/task/",
        "mcp_ref": {"id": "sample"},
        "RepoRef": {"url": "git.internal/team/repo.git", "ref": "main"},
        "WeightRef": {"id": "w-1", "sha256": "a" * 64},
        "DatasetRef": {"id": "d-1", "version": "v1"},
        "RosbagRef": {"id": "bag-1"},
        "ScenarioRef": {"id": "scenario-1"},
        "CadRef": {"id": "cad-1"},
        "DeviceRef": {"id": "dev-1"},
        "BoardRef": {"id": "board-1"},
        "FlightLogRef": {"id": "flight-1"},
        "FieldDataRef": {"id": "field-1"},
        "SourceRef": {"id": "source-1"},
        "ArtifactRef": {"uri": "s3://tidal-artifacts/tenant/task/a.bin", "sha256": "a" * 64},
        "MrRef": {"repo": "git.internal/team/repo.git", "mr_id": 1},
        "FeatureRef": {"id": "f-1", "claim": "feature"},
        "QuantScheme": {"name": "int8"},
        "IspParamSet": {"id": "isp-1"},
        "ThermalCase": {"id": "case-1"},
        "DedupSpec": {"exact": True, "near": True, "threshold": 0.9},
        "ParamGrid": {"kp": [0.1], "kd": [0.1]},
        "dict": {"id": "sample"},
    }
    if item_type in mapping:
        return copy.deepcopy(mapping[item_type])
    if item_type.endswith(("Ref", "Refs", "Spec", "Grid", "Case", "Set", "Scheme", "ParamSet")):
        return {"id": f"{item_type}-1"}
    return "sample"


def fake_params_for(workflow: WorkflowDef) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for name, spec in workflow.params_schema.items():
        if "default" in spec:
            params[name] = copy.deepcopy(spec["default"])
            continue
        declared = str(spec.get("type", "str"))
        values = spec.get("values")
        if isinstance(values, list) and values:
            if declared.startswith("list["):
                count = int(spec.get("min", 1))
                params[name] = [
                    copy.deepcopy(values[index % len(values)])
                    for index in range(max(1, count))
                ]
            else:
                params[name] = copy.deepcopy(values[0])
            continue
        if declared.startswith("list["):
            item_type = declared[5:-1]
            count = int(spec.get("min", 1))
            params[name] = [_sample_scalar(item_type) for _ in range(max(1, count))]
        else:
            params[name] = _sample_scalar(declared)
    return params


COMMON_FAKE_OUTPUTS: dict[str, Any] = {
    "ref_manifest": {"refs": []},
    "tool_result": {"id": "tool-result", "ok": True},
    "plant_model": {"id": "plant"},
    "completion": "generated narrative",
    "stdout": "ok",
    "smoke_ok": True,
    "smoke_log": {"exit_code": 0},
    "compile_report": {"ok": True},
    "coverage_est": {"line": 0.84},
    "lint_report": {"ok": True},
    "build_test_report": {"ok": True},
    "timing_json": {"ok": True},
    "waveform_refs": ["waveform://1"],
    "fix_patches": [{"file": "a.c", "patch": "+fixed"}],
    "verify_log": {"ok": True},
    "approval_token": {"token": "approve-1", "expires_s": 300},
    "dual_approval_token": {"token": "dual-approve-1", "approvers": ["u1", "u2"]},
    "download_approval": {"approved": True, "watermark": True},
    "export_approval": {"approved": True, "export_eligible": True},
    "block_actions": {"blocked": [], "action": "none"},
    "docx_ref": "s3://tidal-artifacts/tenant/task/report.docx",
    "pdf_ref": "s3://tidal-artifacts/tenant/task/report.pdf",
    "docx_refs": ["s3://tidal-artifacts/tenant/task/report.docx"],
    "pdf_refs": ["s3://tidal-artifacts/tenant/task/report.pdf"],
    "file_uris": ["files://uid/report.pdf"],
    "summary_json": {"verdict": "PASS"},
    "summary_md": "# Summary\nPASS",
    "report_md": "# Report",
    "review_md": "# Review",
    "attribution_md": "# Attribution",
    "risk_report_md": "# Risk",
    "draft_md": "Draft based on supplied metrics, no fabricated values.",
    "audit_report_md": "# Audit",
    "impact_report_md": "# Impact",
    "bias_analysis_md": "# Bias",
    "dfm_feedback_md": "# DFM feedback",
    "quality_report_md": "# Quality",
    "rootcause_md": "# Root cause",
    "triage_report_md": "# Triage",
    "clarification_md": "# Clarifications",
    "gap_report_md": "# Gaps",
    "novelty_report_md": "# Novelty",
    "reuse_suggestions_md": "# Reuse",
    "fto_report_md": "# FTO",
    "meeting_material_md": "# Milestones",
    "training_points_md": "# Training",
    "optimization_md": "# Optimization",
    "suggestion_md": "# Suggestions",
    "manual_confirm": [],
    "retest_suggestions": [],
    "example_errors": [],
    "similar_patents": [],
    "owners_json": {"owners": []},
    "child_results_jsonl": [{"cell": "a", "status": "OK"}],
    "artifacts": [{"name": "a"}],
    "refs": [],
    "verified_refs": [{"id": "w1", "sha256": "a" * 64}],
    "failed_refs": [],
    "skipped": 0,
}


def fake_common_output(
    step: StepDef, params: dict[str, Any], resolved_inputs: dict[str, Any]
) -> dict[str, Any]:
    output: dict[str, Any] = {}
    for name in step.outputs:
        if name == "workspace":
            output[name] = copy.deepcopy(_SAMPLE["workspace"])
        elif name == "ref_manifest":
            refs = params.get("candidate_refs") or resolved_inputs.get("candidate_refs") or []
            output[name] = {
                "refs": [
                    {**ref, "computed_sha256": ref.get("sha256", "a" * 64)}
                    if isinstance(ref, dict)
                    else {"id": str(ref), "computed_sha256": "a" * 64}
                    for ref in refs
                ]
            }
        elif name == "verified_refs":
            refs = params.get("candidate_refs") or [{"id": "w1", "sha256": "a" * 64}]
            output[name] = [
                dict(ref) if isinstance(ref, dict) else {"id": str(ref)} for ref in refs
            ]
        elif name in COMMON_FAKE_OUTPUTS:
            output[name] = copy.deepcopy(COMMON_FAKE_OUTPUTS[name])
        elif name in params:
            output[name] = copy.deepcopy(params[name])
        elif name in _SAMPLE:
            output[name] = copy.deepcopy(_SAMPLE[name])
        else:
            output[name] = _fallback_value(name)
    return output


@dataclass
class FakeRun:
    status: str
    step_states: dict[str, str] = field(default_factory=dict)
    outputs_by_step: dict[str, dict[str, Any]] = field(default_factory=dict)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    manifest: dict[str, Any] | None = None
    error: str | None = None

    @property
    def outputs(self) -> dict[str, dict[str, Any]]:
        return self.outputs_by_step


class _FakeLLM:
    def complete(self, prompt: str) -> str:
        del prompt
        return "generated narrative"

    async def chat(self, prompt: str) -> str:
        del prompt
        return "generated narrative"


def run_workflow_fake(
    workflow: WorkflowDef,
    params: dict[str, Any],
    handlers: dict[str, Any],
    *,
    llm: Any | None = None,
) -> FakeRun:
    """Topologically execute a workflow with deterministic fake common steps."""
    from .params import validate_params

    validated = validate_params(workflow.params_schema, params)
    states = {step.id: "pending" for step in workflow.steps}
    merged: dict[str, Any] = dict(validated)
    outputs_by_step: dict[str, dict[str, Any]] = {}
    artifacts: list[dict[str, Any]] = []
    manifest: dict[str, Any] | None = None
    by_id = {step.id: step for step in workflow.steps}

    for step_id in workflow.topological_order():
        step = by_id[step_id]
        if any(states[dependency] != "done" for dependency in step.depends_on):
            states[step_id] = "skipped"
            return FakeRun(
                status="failed",
                step_states=states,
                outputs_by_step=outputs_by_step,
                artifacts=artifacts,
                manifest=manifest,
                error=f"upstream not done for {step_id}",
            )
        resolved = {name: merged.get(name) for name in step.inputs}
        states[step_id] = "running"
        uses = step.uses or ""
        if uses.startswith("common."):
            outputs = fake_common_output(step, validated, resolved)
            if uses == "common.artifact_collect":
                manifest = {
                    "task_id": "fake-task",
                    "workflow_id": workflow.id,
                    "classification": workflow.clearance,
                    "artifacts": [
                        {
                            "name": name,
                            "sha256": sha256_json(value),
                            "input_hash": crypto_hash(workflow.id, name, value),
                        }
                        for name, value in resolved.items()
                        if value is not None
                    ],
                }
                artifacts.extend(manifest["artifacts"])
                outputs["manifest"] = manifest
            outputs_by_step[step_id] = outputs
            merged.update(outputs)
            states[step_id] = "done"
            continue

        from .handlers import resolve_handler

        handler = resolve_handler(uses.removeprefix("domain."), handlers)
        if handler is None:
            states[step_id] = "failed"
            return FakeRun(
                status="failed",
                step_states=states,
                outputs_by_step=outputs_by_step,
                artifacts=artifacts,
                manifest=manifest,
                error=f"missing domain handler: {uses}",
            )
        # Resolve from the full merged state plus direct params.
        concrete = LocalContext(
            inputs={**merged, **resolved},
            params=validated,
            llm=llm or _FakeLLM(),
        )
        result: StepResult = handler.execute(step, concrete)  # type: ignore[assignment]
        if hasattr(result, "__await__"):
            import asyncio

            result = asyncio.run(result)  # type: ignore[arg-type]
        if result.status != "succeeded":
            states[step_id] = "failed"
            return FakeRun(
                status="failed",
                step_states=states,
                outputs_by_step=outputs_by_step,
                artifacts=artifacts,
                manifest=manifest,
                error=f"{workflow.id}/{step_id}: {result.error}",
            )
        outputs_by_step[step_id] = dict(result.outputs)
        merged.update(result.outputs)
        states[step_id] = "done"

    return FakeRun(
        status="succeeded",
        step_states=states,
        outputs_by_step=outputs_by_step,
        artifacts=artifacts,
        manifest=manifest,
    )
