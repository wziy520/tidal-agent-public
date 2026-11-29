"""T-OBS-01: three Grafana dashboards, PromQL and cardinality discipline."""

from __future__ import annotations

import json
import re
from typing import Any

import pytest
from conftest import REPO_ROOT

DASHBOARD_DIR = REPO_ROOT / "deploy" / "grafana" / "dashboards"
DASHBOARDS = {
    "cluster-inference": [
        "vllm:time_to_first_token",
        "vllm:inter_token_latency",
        "tidal_llm_requests_total",
        "vllm:num_requests_waiting",
        "vllm:gpu_cache_usage_perc",
        "vllm:num_preemptions_total",
        "DCGM_FI_PROF_TENSOR_UTIL_RATIO",
        "DCGM_FI_DEV_FB_FREE_BYTES",
        "DCGM_FI_DEV_XID_ERROR",
        "node_pressure_cpu_waiting_seconds_total",
        "kube_deployment_status_replicas_ready",
    ],
    "tidal-scheduling": [
        "tidal_window_open",
        "tidal_window_next_transition_seconds",
        "tidal_headroom",
        "tidal_headroom_stale",
        "tidal_queue_depth",
        "tidal_queue_oldest_age_seconds",
        "tidal_admission_total",
        "tidal_tasks_total",
        "tidal_preemption_total",
        "tidal_checkpoint_total",
        "tidal_resume_seconds_bucket",
        "tidal_pods_running",
        "tidal_llm_tokens_total",
        "tidal_agent_cpu_seconds_total",
        "tidal_pool_headroom",
        "tidal_training_dataloader_stall_seconds",
        "tidal_training_throughput_degradation_ratio",
        "node_pressure_cpu_waiting_seconds_total{pool=\"training\"}",
    ],
    "tenant": [
        "tidal_tenant_quota_used",
        "tidal_tenant_quota_limit",
        "predict_linear",
        "tidal_tasks_total",
        "tidal_task_duration_seconds_bucket",
        "tidal_tenant_drf_share",
        "tidal_egress_denied_total",
        "tidal_sandbox_violation_total",
    ],
}
FORBIDDEN_LABELS = ("task_id", "pod_name", "trace_id", "prompt_hash", "job_name")


@pytest.fixture(scope="module")
def dashboards() -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for name in DASHBOARDS:
        path = DASHBOARD_DIR / f"{name}.json"
        assert path.is_file(), f"missing dashboard {path}"
        result[name] = json.loads(path.read_text(encoding="utf-8"))
    return result


def _panels(document: dict[str, Any]) -> list[dict[str, Any]]:
    panels = list(document.get("panels", []))
    for row in document.get("rows", []):
        panels.extend(row.get("panels", []))
    return panels


def _targets(panel: dict[str, Any]) -> list[dict[str, Any]]:
    return [target for target in panel.get("targets", []) if isinstance(target, dict)]


def test_dashboard_metadata(dashboards) -> None:
    expected_uid = {
        "cluster-inference": "tidal-cluster-inference",
        "tidal-scheduling": "tidal-scheduling",
        "tenant": "tidal-tenant",
    }
    for name, document in dashboards.items():
        assert document["uid"] == expected_uid[name]
        assert document["title"].startswith("TidalAgent")
        assert document.get("schemaVersion")
        assert document.get("refresh")
        assert document.get("time", {}).get("from")


def test_panel_ids_unique_and_targets_valid(dashboards) -> None:
    for name, document in dashboards.items():
        panels = _panels(document)
        assert panels, name
        ids = [panel["id"] for panel in panels]
        assert len(ids) == len(set(ids)), f"duplicate panel ids in {name}"
        for panel in panels:
            assert panel.get("title"), name
            targets = _targets(panel)
            assert targets, f"{name} panel {panel['title']} has no targets"
            datasource = panel.get("datasource") or targets[0].get("datasource")
            assert datasource, f"{name} panel {panel['title']} has no datasource"
            assert datasource.get("type") == "prometheus"
            for target in targets:
                assert target.get("expr", "").strip(), (
                    f"{name}/{panel['title']} has empty expr"
                )


def test_templating_variables(dashboards) -> None:
    for name, document in dashboards.items():
        variables = {item["name"] for item in document["templating"]["list"]}
        assert {"cluster", "tenant", "window"} <= variables, name


def test_required_panels(dashboards) -> None:
    for name, expressions in DASHBOARDS.items():
        document = dashboards[name]
        text = "\n".join(
            target["expr"]
            for panel in _panels(document)
            for target in _targets(panel)
        )
        for fragment in expressions:
            assert fragment in text, f"{name} lacks panel expression for {fragment}"


def test_no_high_cardinality_labels(dashboards) -> None:
    for name, document in dashboards.items():
        for panel in _panels(document):
            for target in _targets(panel):
                expr = target["expr"]
                legend = target.get("legendFormat", "")
                for label in FORBIDDEN_LABELS:
                    assert not re.search(rf"\b{label}\s*[=~]", expr), (
                        f"{name}: high-cardinality label {label} in expr"
                    )
                    assert label not in legend, f"{name}: {label} in legend"
                if target.get("legendFormat"):
                    for label in re.findall(r"\{\{\s*([^}\s]+)\s*\}\}", legend):
                        assert label.split(".")[-1] not in FORBIDDEN_LABELS, (
                            f"{name}: forbidden legend label {label}"
                        )