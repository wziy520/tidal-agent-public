"""TDD acceptance tests for the 66 大型科技制造企业 WorkflowDefs (US-401..US-466)."""

from __future__ import annotations

import pytest

from domain_handlers.rnd import (
    WorkflowRegistry,
    build_handlers,
    fake_params_for,
    run_workflow_fake,
)

EXPECTED_IDS = [f"US-{number}" for number in range(401, 467)]

# Primary domain handler per story, from 13b section 4.2.
PRIMARY_HANDLERS = {
    "US-401": "model_eval",
    "US-402": "slam_replay",
    "US-403": "badcase_cluster",
    "US-404": "planning_sim",
    "US-405": "control_tune",
    "US-406": "training_config_audit",
    "US-407": "algo_mr_review",
    "US-408": "weight_registry_audit",
    "US-409": "quant_prune_eval",
    "US-410": "citation_check",
    "US-411": "reuse_isolation_scan",
    "US-412": "paper_repro",
    "US-413": "label_quality_audit",
    "US-414": "dataset_privacy_dedup",
    "US-415": "firmware_build_matrix",
    "US-416": "hil_test_gen",
    "US-417": "rtos_trace_analysis",
    "US-418": "ota_diff_rollback",
    "US-419": "register_audit_review",
    "US-420": "fpga_impl_review",
    "US-421": "protocol_conformance_gen",
    "US-422": "misra_autofix",
    "US-423": "crash_cluster",
    "US-424": "sdk_impact_analysis",
    "US-425": "firmware_build_matrix",
    "US-426": "power_timing_verify",
    "US-427": "mobile_compat_scan",
    "US-428": "isp_param_regression",
    "US-429": "contract_compat_check",
    "US-430": "sast_triage",
    "US-431": "crash_cluster",
    "US-432": "sdk_doc_sync",
    "US-433": "package_compliance_check",
    "US-434": "i18n_key_audit",
    "US-435": "flaky_triage",
    "US-436": "dfm_rule_check",
    "US-437": "pcb_drc_review",
    "US-438": "thermal_sim_review",
    "US-439": "optical_mtf_analysis",
    "US-440": "rf_sweep_review",
    "US-441": "bom_compliance_scan",
    "US-442": "npi_issue_cluster",
    "US-443": "drawing_change_impact",
    "US-444": "design_checklist_gen",
    "US-445": "component_lifecycle_scan",
    "US-446": "req_testcase_gen",
    "US-447": "reliability_weibull",
    "US-448": "flight_log_analysis",
    "US-449": "cert_gap_analysis",
    "US-450": "test_report_gen",
    "US-451": "defect_trend_cluster",
    "US-452": "geo_desensitize",
    "US-453": "regression_health",
    "US-454": "patent_search",
    "US-455": "fto_analysis",
    "US-456": "doc_multilang",
    "US-457": "manual_variant_trim",
    "US-458": "milestone_risk_scan",
    "US-459": "repo_permission_audit",
    "US-460": "dlp_exfil_scan",
    "US-461": "label_spec_conformance",
    "US-462": "label_dispatch_plan",
    "US-463": "knowledge_reuse_search",
    "US-464": "entity_list_screen",
    "US-465": "classified_isolate",
    "US-466": "repo_asset_ledger",
}


@pytest.fixture(scope="module")
def registry() -> WorkflowRegistry:
    return WorkflowRegistry.load(build_handlers())


def test_all_66_workflows_loaded_with_contiguous_ids(registry: WorkflowRegistry) -> None:
    assert registry.workflow_ids() == EXPECTED_IDS
    assert len(registry.all()) == 66


@pytest.mark.parametrize("workflow_id", EXPECTED_IDS)
def test_workflow_required_fields(registry: WorkflowRegistry, workflow_id: str) -> None:
    wf = registry.get(workflow_id)
    assert wf.title
    assert wf.task_type in {"code_dev", "code_eval", "review", "doc", "data"}
    assert wf.priority in {"P0", "P1", "P2"}
    assert wf.params_schema
    assert wf.context_refs
    assert len(wf.steps) >= 3
    assert wf.distribution
    assert wf.notification["events"]
    assert wf.clearance in {"L1", "L2", "L3", "L4"}
    assert wf.domains
    assert wf.checkpoint
    assert wf.steps[0].id == "s1"
    assert wf.steps[-1].type == "notify"
    assert any(step.type == "artifact_collect" for step in wf.steps)
    assert all(step.uses for step in wf.steps)


@pytest.mark.parametrize("workflow_id", EXPECTED_IDS)
def test_dag_is_acyclic_and_dependencies_resolve(
    registry: WorkflowRegistry, workflow_id: str
) -> None:
    wf = registry.get(workflow_id)
    order = wf.topological_order()
    assert sorted(order) == sorted(step.id for step in wf.steps)
    for step in wf.steps[1:]:
        assert step.depends_on, f"{workflow_id}/{step.id} must have an explicit upstream"
        assert set(step.depends_on) <= {other.id for other in wf.steps}


def test_clearance_matches_spec(registry: WorkflowRegistry) -> None:
    counts = {"L1": 0, "L2": 0, "L3": 0, "L4": 0}
    for wf in registry.all():
        counts[wf.clearance] += 1
    assert counts == {"L1": 3, "L2": 41, "L3": 21, "L4": 1}


def test_distribution_matches_spec(registry: WorkflowRegistry) -> None:
    git_push = [wf.id for wf in registry.all() if "git_push" in wf.distribution]
    file_sync = [wf.id for wf in registry.all() if "file_sync" in wf.distribution]
    webhook = [wf.id for wf in registry.all() if "webhook" in wf.distribution]
    assert len(git_push) == 8
    assert len(file_sync) == 12
    assert webhook == ["US-460"]
    assert all("console" in wf.distribution for wf in registry.all())


def test_l4_workflow_has_dual_approval_and_isolation(registry: WorkflowRegistry) -> None:
    wf = registry.get("US-465")
    assert wf.clearance == "L4"
    gates = [step for step in wf.steps if step.type == "approval_gate"]
    assert len(gates) >= 2
    assert any(step.uses == "domain.classified_isolate" for step in wf.steps)
    assert any(step.uses == "domain.isolation_verify" for step in wf.steps)
    assert wf.distribution == ["console"]


@pytest.mark.parametrize("workflow_id", EXPECTED_IDS)
def test_primary_domain_handler_is_referenced(registry: WorkflowRegistry, workflow_id: str) -> None:
    wf = registry.get(workflow_id)
    used = {
        step.uses.removeprefix("domain.") for step in wf.steps if step.uses.startswith("domain.")
    }
    assert PRIMARY_HANDLERS[workflow_id] in used


def test_every_domain_use_is_registered(registry: WorkflowRegistry) -> None:
    handlers = registry.handlers
    for wf in registry.all():
        for step in wf.steps:
            if step.uses.startswith("domain."):
                assert step.uses.removeprefix("domain.") in handlers


def test_unknown_params_are_rejected(registry: WorkflowRegistry) -> None:
    workflow_id = "US-401"
    params = fake_params_for(registry.get(workflow_id))
    with pytest.raises(ValueError, match="unknown"):
        registry.validate_params(workflow_id, {**params, "surprise": 1})


def test_secret_params_are_rejected(registry: WorkflowRegistry) -> None:
    workflow_id = "US-401"
    params = fake_params_for(registry.get(workflow_id))
    with pytest.raises(ValueError, match="secret"):
        registry.validate_params(workflow_id, {**params, "api_key": "abc"})


def test_external_url_params_are_rejected(registry: WorkflowRegistry) -> None:
    params = fake_params_for(registry.get("US-402"))
    params["repo"] = {"url": "https://evil.example.com/repo.git", "ref": "main"}
    with pytest.raises(ValueError, match="external|http"):
        registry.validate_params("US-402", params)


@pytest.mark.parametrize("workflow_id", EXPECTED_IDS)
def test_each_workflow_executes_end_to_end_fake(
    registry: WorkflowRegistry, workflow_id: str
) -> None:
    wf = registry.get(workflow_id)
    params = fake_params_for(wf)
    run = run_workflow_fake(wf, params, registry.handlers)

    assert run.status == "succeeded", f"{workflow_id}: {run.error}"
    assert set(run.step_states) == {step.id for step in wf.steps}
    assert all(state == "done" for state in run.step_states.values())
    assert run.artifacts, f"{workflow_id} must register artifacts"
    assert run.manifest is not None
    assert run.manifest["classification"] == wf.clearance
