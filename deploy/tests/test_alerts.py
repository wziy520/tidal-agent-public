"""E5-T6/T7/T8: HA/DR alert rules, routing, dashboards and runbook evidence."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import REPO_ROOT, read_yaml

PROM_DIR = REPO_ROOT / "deploy" / "prometheus"
RULE_DIR = PROM_DIR / "rules"
DASHBOARD_DIR = REPO_ROOT / "deploy" / "grafana" / "dashboards"
RUNBOOK = REPO_ROOT / "plans" / "specs" / "07-runbook.md"

HA_ALERTS = {
    "RunnerNotReady",
    "PolicyBundleStale",
    "PolicyDenySpike",
    "BudgetUnavailable",
    "LeaseExpirySurge",
    "AuditAnchorFailed",
    "ChangesetPartialStuck",
    "BackupFailed",
    "WALArchiveLag",
    "PGReplicationLag",
    "RedisFailover",
    "EgressDeniedSpike",
    "CertificateExpiry",
}
NEW_DASHBOARDS = {
    "sovereignty.json": "tidal-sovereignty",
    "dr.json": "tidal-dr",
    "cost.json": "tidal-cost",
}
FORBIDDEN_LABELS = ("task_id", "pod_name", "trace_id", "prompt_hash", "job_name")


def _ha_rule_document() -> dict[str, Any]:
    path = RULE_DIR / "tidal-ha.yaml"
    assert path.is_file(), "deploy/prometheus/rules/tidal-ha.yaml missing"
    return read_yaml(path)


def _ha_rules() -> dict[str, dict[str, Any]]:
    rules: dict[str, dict[str, Any]] = {}
    for group in _ha_rule_document().get("groups", []):
        for rule in group.get("rules", []):
            if "alert" in rule:
                rules[rule["alert"]] = rule
    return rules


def test_ha_alert_rules_complete() -> None:
    rules = _ha_rules()
    assert set(rules) >= HA_ALERTS, HA_ALERTS - set(rules)
    for name in HA_ALERTS:
        rule = rules[name]
        assert rule.get("expr", "").strip(), name
        assert rule["labels"]["severity"] in {"P0", "P1", "P2"}, name
        annotations = rule.get("annotations", {})
        assert annotations.get("summary"), name
        assert "runbook" in annotations, name
        assert "#" in annotations["runbook"], name


def test_ha_recording_rules_for_dr_metrics() -> None:
    records = {
        rule["record"]
        for group in _ha_rule_document().get("groups", [])
        for rule in group.get("rules", [])
        if "record" in rule
    }
    assert {
        "tidal:backup_age_seconds:5m",
        "tidal:wal_archive_lag:5m",
        "tidal:pg_replication_lag:5m",
    } <= records


def test_ha_alertmanager_inhibition_and_routing() -> None:
    path = PROM_DIR / "alertmanager" / "alertmanager-config.yaml"
    document = read_yaml(path)
    receivers = {route["receiver"] for route in document["route"].get("routes", [])}
    assert {"pager", "oncall-im", "ticket"} <= receivers
    text = yaml.safe_dump(document)
    for alert in (
        "BackupFailed",
        "WALArchiveLag",
        "PGReplicationLag",
        "RedisFailover",
        "MaintenanceSilence",
    ):
        assert alert in text, alert
    inhibit = document.get("inhibit_rules", [])
    assert len(inhibit) >= 7
    assert any("PGPrimaryDown" in rule["source_matchers"][0] for rule in inhibit)


def _promtool() -> str:
    binary = os.environ.get("PROMTOOL_BIN") or shutil.which("promtool")
    if not binary or not Path(binary).is_file():
        pytest.skip("promtool not installed; YAML structure validated instead")
    return binary


def test_promtool_check_ha_rules_if_available() -> None:
    promtool = _promtool()
    result = subprocess.run(
        [promtool, "check", "rules", str(RULE_DIR / "tidal-ha.yaml")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_promtool_ha_unit_tests_if_available() -> None:
    promtool = _promtool()
    test_file = PROM_DIR / "tests" / "tidal-ha-rules-test.yaml"
    assert test_file.is_file()
    result = subprocess.run(
        [promtool, "test", "rules", test_file.name],
        cwd=str(test_file.parent),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SUCCESS" in result.stdout


@pytest.mark.parametrize("filename,uid", sorted(NEW_DASHBOARDS.items()))
def test_new_dashboards_structure(filename: str, uid: str) -> None:
    path = DASHBOARD_DIR / filename
    assert path.is_file(), path
    document = json.loads(path.read_text(encoding="utf-8"))
    assert document["uid"] == uid
    assert document["title"].startswith("TidalAgent")
    assert document.get("schemaVersion")
    assert document.get("refresh")
    assert document.get("time", {}).get("from")

    variables = {item["name"] for item in document["templating"]["list"]}
    assert {"cluster", "tenant", "window"} <= variables

    panels = document.get("panels", [])
    assert panels
    ids = [panel["id"] for panel in panels]
    assert len(ids) == len(set(ids))
    expressions: list[str] = []
    for panel in panels:
        assert panel.get("title")
        targets = panel.get("targets", [])
        assert targets, panel["title"]
        datasource = panel.get("datasource") or targets[0].get("datasource")
        assert datasource and datasource["type"] == "prometheus"
        for target in targets:
            assert target.get("expr", "").strip()
            expressions.append(target["expr"])
            legend = target.get("legendFormat", "")
            for label in FORBIDDEN_LABELS:
                assert not re.search(rf"\b{label}\s*[=~]", target["expr"])
                assert label not in legend
    return expressions


def test_dashboards_cover_sovereignty_dr_and_cost() -> None:
    required = {
        "sovereignty.json": [
            "egress_denied_total",
            "model_endpoint_rejected_total",
            "audit_anchor_age_seconds",
            "policy_decisions_total",
        ],
        "dr.json": [
            "backup_last_success_timestamp",
            "wal_archive_lag_seconds",
            "pg_replication_lag_seconds",
            "dr_drill_success",
            "dr_drill_duration_seconds",
            "kube_deployment_status_replicas_ready",
        ],
        "cost.json": [
            "tidal_llm_tokens_total",
            "tidal_llm_requests_total",
            "tenant",
            "predict_linear",
        ],
    }
    for filename, fragments in required.items():
        document = json.loads((DASHBOARD_DIR / filename).read_text(encoding="utf-8"))
        text = "\n".join(
            target["expr"]
            for panel in document.get("panels", [])
            for target in panel.get("targets", [])
        )
        for fragment in fragments:
            assert fragment in text, f"{filename} lacks {fragment}"


def test_runbook_documents_ha_dr_operations() -> None:
    text = RUNBOOK.read_text(encoding="utf-8")
    for keyword in (
        "HA/DR",
        "备份",
        "PITR",
        "RTO",
        "RPO",
        "dr_drill.sh",
        "BackupFailed",
        "WALArchiveLag",
        "PGReplicationLag",
        "季度演练",
        "值班",
    ):
        assert keyword in text, keyword