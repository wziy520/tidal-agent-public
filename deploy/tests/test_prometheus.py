"""T-OBS-02/03: alert rules, recording rules, ServiceMonitors, Alertmanager."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import REPO_ROOT, read_yaml, read_yaml_all

PROM_DIR = REPO_ROOT / "deploy" / "prometheus"
RULE_DIR = PROM_DIR / "rules"

REQUIRED_ALERTS = {
    "InferenceTTFTBreach",
    "InferenceTPOTBreach",
    "ErrorBudgetBurnFast",
    "HeadroomLow",
    "HeadroomStale",
    "HeadroomCriticallyLow",
    "TrainingHeadroomLow",
    "TrainingDataloaderStall",
    "TrainingThroughputDegraded",
    "QueueBacklog",
    "QueueStarvation",
    "PreemptionStorm",
    "CheckpointFailureHigh",
    "PreemptionRecoveryLow",
    "MiningSuspectCpuFullZeroLLM",
    "TidalServiceDown",
    "PGPrimaryDown",
    "RedisDown",
    "SchedulerLeaderLost",
    "WatchdogStale",
    "KueueStoppedUnexpectedly",
}
REQUIRED_RECORDS = {
    "tidal:inference_ttft_p99:5m",
    "tidal:inference_tpot_p99:5m",
    "tidal:llm_error_ratio:5m",
    "tidal:checkpoint_failure_ratio:10m",
}
FORBIDDEN_LABELS = ("task_id", "pod_name", "trace_id", "prompt_hash", "job_name")


def _rule_documents() -> list[dict[str, Any]]:
    documents: list[dict[str, Any]] = []
    for path in sorted(RULE_DIR.glob("*.yaml")):
        documents.extend(read_yaml_all(path))
    assert documents, "no rule files found"
    return documents


def test_rule_files_exist() -> None:
    expected = {
        "tidal-slo.yaml",
        "tidal-headroom.yaml",
        "tidal-queue.yaml",
        "tidal-preemption.yaml",
        "tidal-abuse.yaml",
        "tidal-platform.yaml",
    }
    assert expected <= {path.name for path in RULE_DIR.glob("*.yaml")}
    assert (PROM_DIR / "recording-rules.yaml").is_file() or any(
        "tidal:inference_ttft_p99:5m" in path.read_text(encoding="utf-8")
        for path in RULE_DIR.glob("*.yaml")
    )


def test_alerts_and_recording_rules_complete() -> None:
    alerts: set[str] = set()
    records: set[str] = set()
    for document in _rule_documents():
        for group in document.get("groups", []):
            for rule in group.get("rules", []):
                assert rule.get("expr", "").strip(), rule
                if "alert" in rule:
                    alerts.add(rule["alert"])
                    assert rule.get("labels", {}).get("severity") in {
                        "P0",
                        "P1",
                        "P2",
                        "P3",
                    }, rule["alert"]
                if "record" in rule:
                    records.add(rule["record"])
    assert alerts >= REQUIRED_ALERTS, REQUIRED_ALERTS - alerts
    assert records >= REQUIRED_RECORDS, REQUIRED_RECORDS - records


def test_slo_thresholds() -> None:
    text = "\n".join(
        path.read_text(encoding="utf-8") for path in RULE_DIR.glob("*.yaml")
    )
    assert "> 5" in text  # TTFT p99 redline (D-019)
    assert "> 0.2" in text  # TPOT p99 redline (D-019)
    assert "14.4 * 0.01" in text
    assert "tidal_pool_headroom{pool=\"default\"} < 0.15" in text
    assert "tidal_pool_headroom{pool=\"training\"} < 0.15" in text
    assert "> 5000" in text
    assert "* 60 > 12" in text
    assert "tidal_llm_requests_total[15m]\" == 0" in text or (
        "tidal_llm_requests_total[15m])) == 0" in text
    )


def test_window_aware_suppression_expressions() -> None:
    text = "\n".join(
        path.read_text(encoding="utf-8") for path in RULE_DIR.glob("*.yaml")
    )
    assert "tidal_window_open == 1" in text
    assert "tidal_window_open == 0" in text or "unless" in text


def test_no_high_cardinality_labels() -> None:
    for path in RULE_DIR.glob("*.yaml"):
        text = path.read_text(encoding="utf-8")
        for label in FORBIDDEN_LABELS:
            assert f"{label}=" not in text, f"{label} in {path.name}"


def test_servicemonitors() -> None:
    files = list((PROM_DIR / "servicemonitors").glob("*.yaml"))
    assert files
    monitors: list[dict[str, Any]] = []
    for path in files:
        monitors.extend(read_yaml_all(path))
    assert len(monitors) == 7
    for monitor in monitors:
        assert monitor["kind"] == "ServiceMonitor"
        assert monitor["metadata"]["labels"]["prometheus"] == "tidal"
        endpoint = monitor["spec"]["endpoints"][0]
        assert endpoint["path"] == "/metrics"
        assert endpoint["interval"]
        assert monitor["spec"]["selector"]["matchLabels"][
            "app.kubernetes.io/name"
        ].startswith("tidal-")


def test_alertmanager_routing_and_inhibition() -> None:
    path = PROM_DIR / "alertmanager" / "alertmanager-config.yaml"
    document = read_yaml(path)
    config = document["route"]
    receivers = {route["receiver"] for route in config.get("routes", [])}
    assert {"pager", "oncall-im", "ticket"} <= receivers
    assert config["group_by"]
    text = yaml.safe_dump(document)
    assert "HeadroomStale" in text
    assert "HeadroomLow" in text
    assert "NodeNotReady" in text
    assert "TidalClusterDown" in text
    inhibit = document.get("inhibit_rules", [])
    assert len(inhibit) >= 4


def _promtool() -> str:
    binary = os.environ.get("PROMTOOL_BIN") or shutil.which("promtool")
    if not binary or not Path(binary).is_file():
        pytest.skip("promtool not installed; YAML structure validated instead")
    return binary


def test_promtool_check_rules_if_available() -> None:
    promtool = _promtool()
    for path in RULE_DIR.glob("*.yaml"):
        result = subprocess.run(
            [promtool, "check", "rules", str(path)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr


def test_promtool_unit_tests_if_available() -> None:
    promtool = _promtool()
    test_files = sorted((PROM_DIR / "tests").glob("*.yaml"))
    assert test_files, "no promtool rule tests found"
    for test_file in test_files:
        result = subprocess.run(
            [promtool, "test", "rules", str(test_file.name)],
            cwd=str(test_file.parent),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, test_file.name + "\n" + result.stdout + result.stderr
        assert "SUCCESS" in result.stdout