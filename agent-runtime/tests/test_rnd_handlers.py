"""TDD acceptance tests for the 大型科技制造企业 domain handlers (13b section 3)."""

from __future__ import annotations

import copy

import pytest

from domain_handlers.rnd import (
    LocalContext,
    StepDef,
    build_handlers,
    sample_inputs_for,
)

HANDLERS = build_handlers()


def _step_for(name: str, inputs: dict) -> StepDef:
    return StepDef(
        id="s1",
        type="domain",
        uses=name,
        inputs={key: key for key in inputs},
    )


async def call(name: str, **inputs):
    handler = HANDLERS[name]
    ctx = LocalContext(inputs=inputs, params={})
    return await handler.execute(_step_for(name, inputs), ctx)


def outputs_of(result) -> dict:
    assert result.status == "succeeded", result.error
    return result.outputs


@pytest.mark.parametrize("name", sorted(HANDLERS))
def test_handler_declares_contract(name: str) -> None:
    handler = HANDLERS[name]
    assert handler.name == name
    assert handler.outputs
    assert handler.description


@pytest.mark.parametrize("name", sorted(HANDLERS))
@pytest.mark.asyncio
async def test_every_handler_executes_with_sample_inputs(name: str) -> None:
    handler = HANDLERS[name]
    inputs = sample_inputs_for(handler)
    snapshot = copy.deepcopy(inputs)
    result = await call(name, **inputs)
    assert result.status == "succeeded", result.error
    assert set(handler.outputs) <= set(result.outputs)
    assert inputs == snapshot, "handlers must not mutate their inputs"


@pytest.mark.parametrize("name", sorted(HANDLERS))
@pytest.mark.asyncio
async def test_handler_rejects_missing_required_input(name: str) -> None:
    handler = HANDLERS[name]
    if not handler.required_inputs:
        pytest.skip("handler has no required inputs")
    inputs = sample_inputs_for(handler)
    for key in handler.required_inputs:
        inputs.pop(key, None)
    result = await call(name, **inputs)
    assert result.status == "failed"
    assert "missing" in (result.error or "")


@pytest.mark.asyncio
async def test_verify_ref_hash_splits_good_and_bad() -> None:
    manifest = {
        "refs": [
            {"id": "good", "sha256": "a" * 64, "computed_sha256": "a" * 64},
            {"id": "bad", "sha256": "b" * 64, "computed_sha256": "c" * 64},
        ]
    }
    out = outputs_of(await call("verify_ref_hash", ref_manifest=manifest))
    assert [item["id"] for item in out["verified_refs"]] == ["good"]
    assert out["failed_refs"][0]["id"] == "bad"
    assert out["failed_refs"][0]["reason"] == "hash_mismatch"


@pytest.mark.asyncio
async def test_model_eval_matrix_covers_weight_times_dataset() -> None:
    out = outputs_of(
        await call(
            "model_eval",
            verified_refs=[{"id": "w1"}, {"id": "w2"}],
            eval_sets=[{"id": "d1"}, {"id": "d2"}],
            metrics=["mAP", "recall"],
        )
    )
    matrix = out["metrics_jsonl"]
    assert len(matrix) == 4
    assert {row["weight_id"] for row in matrix} == {"w1", "w2"}
    assert {row["dataset_id"] for row in matrix} == {"d1", "d2"}
    assert all(0.0 <= row["mAP"] <= 1.0 for row in matrix)


@pytest.mark.asyncio
async def test_aggregate_eval_applies_gate_and_excludes_failed() -> None:
    rows = [
        {"weight_id": "w1", "dataset_id": "d1", "mAP": 0.9, "status": "OK"},
        {"weight_id": "w1", "dataset_id": "d2", "mAP": 0.8, "status": "OK"},
        {"weight_id": "w1", "dataset_id": "d3", "mAP": 0.0, "status": "FAILED"},
    ]
    out = outputs_of(await call("aggregate_eval", matrix_jsonl=rows, gate=0.95))
    assert out["summary_json"]["verdict"] == "BLOCKED"
    assert out["summary_json"]["mean"]["mAP"] == pytest.approx(0.85)
    assert out["report_md"].startswith("BLOCKED")


@pytest.mark.asyncio
async def test_slam_replay_and_regression_gate() -> None:
    replay = outputs_of(
        await call(
            "slam_replay",
            workspace={"path": "/w"},
            datasets=[{"id": "d1"}, {"id": "d2"}],
            baseline_traj={"id": "base"},
            baseline_ate={},
        )
    )
    assert len(replay["ate_rpe_jsonl"]) == 2
    rows = replay["ate_rpe_jsonl"]
    rows[0]["ate_pct"] = 5.0
    rows[1]["ate_pct"] = 42.0
    for row in rows:
        row["provenance"] = "measured"
    gate = outputs_of(await call("regression_gate", ate_rpe_jsonl=rows, ate_threshold_pct=10.0))
    assert [item["dataset_id"] for item in gate["blocked_list"]] == ["d2"]


@pytest.mark.asyncio
async def test_badcase_cluster_respects_max_and_min_size() -> None:
    rows = [{"sample_id": f"s{i}", "scene": f"scene-{i % 7}", "error": "miss"} for i in range(70)]
    out = outputs_of(
        await call(
            "badcase_cluster",
            eval_rows=rows,
            sample_index={"samples": rows},
            max_clusters=3,
            min_cluster_size=5,
        )
    )
    clusters = out["clusters_json"]["clusters"]
    assert len(clusters) <= 3
    assert all(cluster["size"] >= 5 for cluster in clusters)
    assert out["clusters_json"]["contains_image_binary"] is False


@pytest.mark.asyncio
async def test_planning_sim_and_aggregate_verdict() -> None:
    sim = outputs_of(
        await call(
            "planning_sim",
            workspace={"path": "/w"},
            scenarios=["a", "b", "c", "crash_case"],
        )
    )
    results = sim["sim_results_jsonl"]
    assert len(results) == 4
    assert any(row["status"] == "ERROR" for row in results)
    aggregate = outputs_of(
        await call("sim_aggregate", sim_results_jsonl=results, gate_success_rate=0.99)
    )
    assert aggregate["summary_json"]["success_rate"] == pytest.approx(2 / 3)
    assert aggregate["verdict"] == "MANUAL_REVIEW"
    assert aggregate["summary_json"]["gate_enforced"] is False


@pytest.mark.asyncio
async def test_control_tune_marks_unstable_and_recommends_neighborhood() -> None:
    tune = outputs_of(
        await call(
            "control_tune",
            plant_model={"id": "plant"},
            param_grid={"kp": [0.1, 5.0], "kd": [0.1, 2.0]},
        )
    )
    assert any(row["status"] == "UNSTABLE" for row in tune["tune_results_jsonl"])
    rec = outputs_of(
        await call(
            "stability_recommend",
            tune_results_jsonl=tune["tune_results_jsonl"],
            neighborhood=3,
        )
    )
    assert rec["recommend_json"]["requires_neighborhood_checks"] >= 3
    assert "bode_md" in rec


@pytest.mark.asyncio
async def test_training_config_audit_detects_seed_and_overlap() -> None:
    out = outputs_of(
        await call(
            "training_config_audit",
            workspace={
                "configs": {
                    "train.yaml": "data: train.csv\nval: train.csv\nlr: 0.1\n",
                },
                "paths": ["/abs/data.csv"],
            },
            config_paths=["train.yaml"],
            code_paths=["train.py"],
        )
    )
    codes = {finding["code"] for finding in out["findings_json"]["findings"]}
    assert {"missing_seed", "train_val_overlap"} <= codes


@pytest.mark.asyncio
async def test_weight_path_guard_never_reads_weight_bytes() -> None:
    out = outputs_of(
        await call(
            "weight_path_guard",
            changed_files=["models/weights.bin", "src/train.py"],
            weight_paths=["models/weights.bin"],
        )
    )
    assert out["path_audit"]["blocked"] == ["models/weights.bin"]
    assert out["path_audit"]["weight_bytes_read"] == 0


@pytest.mark.asyncio
async def test_weight_registry_audit_three_way_classification() -> None:
    out = outputs_of(
        await call(
            "weight_registry_audit",
            bucket_manifest={
                "objects": [
                    {"key": "w1.bin", "sha256": "a" * 64},
                    {"key": "w2.bin", "sha256": "b" * 64},
                ]
            },
            shard_prefixes=[""],
            registry_rows=[{"path": "w1.bin", "sha256": "a" * 64}],
        )
    )
    statuses = {row["path"]: row["status"] for row in out["hash_index_jsonl"]}
    assert statuses["w1.bin"] == "registered"
    assert statuses["w2.bin"] == "unregistered"


@pytest.mark.asyncio
async def test_citation_check_flags_fabricated_metric() -> None:
    out = outputs_of(
        await call(
            "citation_check",
            draft_md="Recall reaches 99.9% on the benchmark.",
            metrics_rows=[{"metric": "recall", "value": 0.8}],
        )
    )
    assert out["citation_report"]["passed"] is False
    assert out["citation_report"]["unsupported"]


@pytest.mark.asyncio
async def test_firmware_build_matrix_per_board_and_env_failure() -> None:
    out = outputs_of(
        await call(
            "firmware_build_matrix",
            workspace={"path": "/w"},
            boards=[{"id": "b1"}, {"id": "b2"}],
            toolchain_meta={"version": "gcc-13", "available": True},
        )
    )
    rows = out["build_results_jsonl"]
    assert {row["board"] for row in rows} == {"b1", "b2"}
    assert all(row["artifact"].startswith("sha256:") for row in rows if row["status"] == "OK")


@pytest.mark.asyncio
async def test_misra_delta_only_reports_new_violations() -> None:
    out = outputs_of(
        await call(
            "misra_delta",
            build_results_jsonl=[{"board": "b1", "violations": ["R1", "R2"]}],
            logs={},
            baseline={"violations": ["R1"]},
        )
    )
    assert out["new_violations_json"]["new"] == ["R2"]


@pytest.mark.asyncio
async def test_rtos_trace_analysis_flags_stack_margin_and_missing_map() -> None:
    out = outputs_of(
        await call(
            "rtos_trace_analysis",
            trace={"tasks": [{"name": "main", "stack_used": 950, "stack_size": 1024}]},
            map_file={"symbols": {"main": 0x1000}},
            stack_margin_threshold=15.0,
        )
    )
    assert out["stack_watermark_json"]["high_risk"]
    failed = await call("rtos_trace_analysis", trace={"tasks": []}, map_file=None)
    assert failed.status == "failed"
    assert "map" in (failed.error or "")


@pytest.mark.asyncio
async def test_ota_diff_rollback_and_verify() -> None:
    out = outputs_of(
        await call(
            "ota_diff_rollback",
            bin_meta={
                "old": {"sha256": "a" * 64, "size": 1000},
                "new": {"sha256": "b" * 64, "size": 1300},
            },
            device_meta=[{"id": "dev1"}],
            power_cut_points=[10, 50, 90],
        )
    )
    assert out["diff_pkg"]["compression_ratio"] < 1.0
    assert len(out["upgrade_logs"]) == 1
    verify = outputs_of(
        await call(
            "ota_verify",
            diff_pkg=out["diff_pkg"],
            upgrade_logs=out["upgrade_logs"],
            rollback_logs=out["rollback_logs"],
        )
    )
    assert "verify_report_md" in verify


@pytest.mark.asyncio
async def test_fpga_impl_review_license_queue_and_metrics() -> None:
    out = outputs_of(
        await call(
            "fpga_impl_review",
            workspace={"path": "/w"},
            constraints={"clock_mhz": 200},
            target_part="xcu250",
            license_state={"available": 0, "wait_minutes": 30},
        )
    )
    assert out["timing_json"]["verdict"] == "QUEUED"
    assert out["resource_json"]["lut_pct"] <= 100


@pytest.mark.asyncio
async def test_protocol_conformance_generates_exception_transitions() -> None:
    out = outputs_of(
        await call(
            "protocol_conformance_gen",
            spec_sections=[{"id": "ch1", "states": ["IDLE", "CONNECT", "ERROR"]}],
            state_machine={"transitions": [["IDLE", "CONNECT"], ["CONNECT", "ERROR"]]},
            min_exception_transitions=2,
        )
    )
    assert out["testcases_jsonl"]
    exception_cases = [case for case in out["testcases_jsonl"] if case["kind"] == "exception"]
    assert len(exception_cases) >= 2


@pytest.mark.asyncio
async def test_crash_cluster_modes_and_symbol_missing() -> None:
    firmware = outputs_of(
        await call(
            "crash_cluster",
            dump_meta=[
                {"id": "d1", "signal": "SIGSEGV", "frames": ["a", "b"]},
                {"id": "d2", "signal": "SIGSEGV", "frames": ["a", "b"]},
            ],
            symbols={"symbols": {}},
            cluster_threshold=0.85,
            mode="firmware",
        )
    )
    assert len(firmware["clusters_json"]["clusters"]) == 1
    assert firmware["symbol_missing"]
    app = outputs_of(
        await call(
            "crash_cluster",
            crash_rows=[{"id": "c1", "stack": "x"}],
            release_meta={"versions": ["1.0"]},
            max_clusters=5,
            mode="app",
        )
    )
    assert app["clusters_json"]["clusters"]


@pytest.mark.asyncio
async def test_expand_matrix_and_summary() -> None:
    cells = outputs_of(
        await call(
            "expand_matrix",
            chips=["A", "B"],
            boards=[{"id": "b1"}, {"id": "b2"}],
            configs=["debug", "release"],
        )
    )["matrix_cells"]
    assert len(cells) == 8
    summary = outputs_of(
        await call(
            "matrix_summary",
            child_results_jsonl=[
                {"cell": "a", "status": "OK"},
                {"cell": "b", "status": "ENV_FAIL"},
                {"cell": "c", "status": "FAIL"},
            ],
        )
    )
    assert summary["summary_json"]["succeeded"] == 1
    assert summary["summary_json"]["env_failures"] == 1


@pytest.mark.asyncio
async def test_isp_gate_flags_noise_regression() -> None:
    out = outputs_of(
        await call(
            "isp_gate",
            metrics_jsonl=[
                {"param_set": "p1", "noise": 0.10},
                {"param_set": "p2", "noise": 0.01},
            ],
            noise_regression_threshold=0.03,
        )
    )
    assert [row["param_set"] for row in out["regression_list"]] == ["p1"]


@pytest.mark.asyncio
async def test_dfm_thermal_and_optical_metrics() -> None:
    dfm = outputs_of(
        await call(
            "dfm_rule_check",
            model_manifest=[{"id": "part1", "min_wall_mm": 0.6, "draft_deg": 0.4}],
            rules={"min_wall_mm": 1.0, "min_draft_deg": 1.0},
            processes=["cnc"],
            min_wall_mm=1.0,
        )
    )
    assert dfm["dfm_findings_jsonl"]
    thermal = outputs_of(
        await call(
            "thermal_sim_review",
            case_inputs=[{"id": "c1", "ambient_c": 45}, {"id": "c2", "ambient_c": 85}],
            cad_ref={"id": "cad1"},
        )
    )
    assert len(thermal["thermal_results_jsonl"]) == 2
    optical = outputs_of(
        await call(
            "optical_mtf_analysis",
            measurement_rows=[
                {"batch": "b1", "mtf50": 0.8},
                {"batch": "b2", "mtf50": 0.3},
            ],
            metrics=["mtf50"],
        )
    )
    assert len(optical["mtf_stats_json"]["batches"]) == 2


@pytest.mark.asyncio
async def test_reliability_weibull_reports_ci_and_small_sample() -> None:
    out = outputs_of(
        await call(
            "reliability_weibull",
            life_rows=[{"hours": 100}, {"hours": 200}, {"hours": 300}],
            distribution="weibull",
            confidence=0.9,
            acceleration_model="arrhenius",
        )
    )
    assert out["mtbf"] > 0
    assert out["ci_json"]["low"] <= out["mtbf"] <= out["ci_json"]["high"]
    assert out["fit_params"]["sample_confidence"] in {"sufficient", "insufficient"}


@pytest.mark.asyncio
async def test_flight_log_analysis_detects_gps_jump_and_geo_reduce() -> None:
    out = outputs_of(
        await call(
            "flight_log_analysis",
            log_manifest=[
                {
                    "id": "f1",
                    "samples": [
                        {"t": 0, "lat": 30.0, "lon": 120.0, "pitch": 0.0, "voltage": 12.0},
                        {"t": 1, "lat": 31.0, "lon": 121.0, "pitch": 40.0, "voltage": 10.0},
                    ],
                }
            ],
            detect=["attitude", "power", "gps_jump", "crash_precursor"],
        )
    )
    kinds = {row["kind"] for row in out["anomaly_jsonl"]}
    assert "gps_jump" in kinds
    reduced = outputs_of(
        await call("geo_reduce", anomaly_jsonl=out["anomaly_jsonl"], geo_precision="grid_100m")
    )
    assert reduced["desensitized_json"]["precision"] == "grid_100m"
    assert all(len(str(item["geo"])) <= 12 for item in reduced["desensitized_json"]["items"])


@pytest.mark.asyncio
async def test_test_report_reconcile_rejects_mismatch() -> None:
    test_rows = [
        {"case": "c1", "status": "passed"},
        {"case": "c2", "status": "failed"},
        {"case": "c3", "status": "not_run"},
    ]
    report = outputs_of(
        await call(
            "test_report_gen",
            test_rows=test_rows,
            defect_rows=[{"id": "bug1", "severity": "major"}],
            environment_info={"os": "linux"},
            template="standard_test_report",
        )
    )
    assert report["report_json"]["executed"] == 2
    assert report["report_json"]["not_run"] == 1
    ok = outputs_of(
        await call("report_reconcile", report_json=report["report_json"], test_rows=test_rows)
    )
    assert ok["reconcile_report"]["consistent"] is True
    bad = await call(
        "report_reconcile",
        report_json={**report["report_json"], "passed": 99},
        test_rows=test_rows,
    )
    assert bad.status == "failed"


@pytest.mark.asyncio
async def test_geo_desensitize_evidence_and_irreversibility() -> None:
    out = outputs_of(
        await call(
            "geo_desensitize",
            field_manifest=[{"id": "vid1", "frames": 50, "lat": 30.123456, "lon": 120.654321}],
            rules=["geo_grid", "face_blur", "plate_blur", "restricted_area"],
            restricted_areas={"areas": [{"name": "base", "bbox": [30, 120, 31, 121]}]},
        )
    )
    evidence = out["evidence_json"]
    assert {"version", "time", "operator", "sha256"} <= set(evidence)
    verify = outputs_of(
        await call(
            "desense_verify",
            desensitized_manifest=out["desensitized_manifest"],
            evidence_json=evidence,
        )
    )
    assert verify["spotcheck_report"]["irreversible"] is True


@pytest.mark.asyncio
async def test_patent_search_empty_scope_and_fto_legal_flag() -> None:
    out = outputs_of(
        await call(
            "patent_search",
            disclosure={"id": "d1"},
            patent_candidates=[],
            top_k=20,
        )
    )
    assert out["similar_patents_jsonl"] == []
    assert out["search_scope"]["range"] == "internal_plus_licensed"
    fto = outputs_of(
        await call(
            "fto_analysis",
            features=[{"id": "f1", "claim": "auto return"}],
            patents=[{"id": "p1", "claims": ["auto return"], "active": True}],
            jurisdiction_filter={"US": "active_only"},
        )
    )
    assert fto["legal_flags"]
    assert fto["risk_matrix_json"]["requires_legal_judgment"] is True


@pytest.mark.asyncio
async def test_repo_permission_audit_detects_departed_and_overgrant() -> None:
    out = outputs_of(
        await call(
            "repo_permission_audit",
            iam_rows=[
                {"uid": "u1", "status": "departed", "repos": ["r1"]},
                {"uid": "u2", "status": "active", "role": "read", "repos": ["r1"]},
            ],
            repo_permissions={"r1": {"required_role": "read", "public": False}},
            check=["over_grant", "departed", "cross_project", "public_l2"],
        )
    )
    codes = {row["code"] for row in out["permission_findings_jsonl"]}
    assert "departed" in codes


@pytest.mark.asyncio
async def test_dlp_exfil_scan_blocks_l3_fingerprint() -> None:
    out = outputs_of(
        await call(
            "dlp_exfil_scan",
            dlp_events=[
                {"id": "e1", "action": "upload", "classification": "L3", "sha256": "a" * 64},
                {"id": "e2", "action": "commit", "classification": "L2", "sha256": "b" * 64},
            ],
            siem_events=[],
            fingerprints=[{"sha256": "a" * 64}],
        )
    )
    assert out["incidents_jsonl"][0]["severity"] == "critical"
    assert out["incidents_jsonl"][0]["block"] is True
    assert out["incidents_jsonl"][0]["content_retained"] is False


@pytest.mark.asyncio
async def test_label_dispatch_downweights_low_quality() -> None:
    out = outputs_of(
        await call(
            "label_dispatch_plan",
            batch_meta=[{"id": "b1", "required_skill": "lidar", "size": 100}],
            annotator_profiles=[
                {"uid": "u1", "skills": ["lidar"], "quality": 0.95},
                {"uid": "u2", "skills": ["lidar"], "quality": 0.55},
            ],
            quality_history={"u1": [], "u2": []},
            skill_requirements={"required_skill": "lidar"},
            quality_weight=0.6,
        )
    )
    plan = out["dispatch_plan_json"]["assignments"]
    assert plan[0]["uid"] == "u1"
    assert any(item["uid"] == "u2" for item in out["review_assignments"])


@pytest.mark.asyncio
async def test_knowledge_search_filters_acl_and_marks_weak() -> None:
    out = outputs_of(
        await call(
            "knowledge_reuse_search",
            query_text="thermal design margin",
            candidate_docs=[
                {"id": "k1", "acl": ["team-a"], "text": "thermal design margin lesson"},
                {"id": "k2", "acl": ["team-b"], "text": "thermal design margin secret"},
            ],
            top_k=5,
            allowed_projects=["team-a"],
        )
    )
    assert [item["id"] for item in out["experiences_json"]] == ["k1"]
    assert out["experiences_json"][0]["confidence"] in {"strong", "weak"}


@pytest.mark.asyncio
async def test_entity_screen_records_hits_and_list_version() -> None:
    out = outputs_of(
        await call(
            "entity_list_screen",
            suppliers=[{"name": "Acme"}],
            vendors=[{"name": "Beta"}],
            oss_deps=[{"name": "libx"}],
            control_lists={"version": "2026-11", "entities": ["Acme"]},
        )
    )
    statuses = {row["name"]: row["status"] for row in out["screen_results_jsonl"]}
    assert statuses["Acme"] == "hit"
    assert statuses["Beta"] == "clear"
    assert out["screen_results_jsonl"][0]["list_version"] == "2026-11"


@pytest.mark.asyncio
async def test_classified_isolate_proves_isolation() -> None:
    out = outputs_of(
        await call(
            "classified_isolate",
            tenant_policy={"node_pool": "classified", "network": "none"},
            workload_ref={"id": "eval-1"},
            dual_approval_token={"token": "t", "approvers": ["a", "b"]},
        )
    )
    proof = out["isolation_proof"]
    assert proof["node_pool"] == "classified"
    assert proof["public_network"] is False
    assert proof["kms_partition"] == "independent"
    verify = outputs_of(await call("isolation_verify", isolation_proof=proof))
    assert verify["isolation_report"]["verified"] is True


@pytest.mark.asyncio
async def test_repo_asset_ledger_marks_orphans() -> None:
    out = outputs_of(
        await call(
            "repo_asset_ledger",
            repo_metadata=[
                {"name": "old", "last_commit_days": 400, "deps": [], "dependents": []},
                {"name": "used", "last_commit_days": 400, "deps": [], "dependents": ["x"]},
            ],
            artifact_metadata=[],
            ownership={"old": "team-a"},
            orphan_months=12,
        )
    )
    assert [item["name"] for item in out["orphan_candidates"]] == ["old"]
    summary = outputs_of(
        await call(
            "ledger_summary",
            asset_graph_json=out["asset_graph_json"],
            orphan_candidates=out["orphan_candidates"],
        )
    )
    assert "ledger_report_md" in summary
