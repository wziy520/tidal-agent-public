"""P2: CNPG operator-level manifests and failover/PITR drill planning.

Local tests only render YAML and run the drill's offline plan path.  A real
3-instance CNPG cluster + operator failover cannot run on this workstation, so
the execute path is marked production-only in the runbook.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import yaml
from conftest import (
    KUSTOMIZE_DIR,
    REPO_ROOT,
    SCRIPTS_DIR,
    by_kind,
    by_name,
    read_yaml,
    read_yaml_all,
)

DRILL = SCRIPTS_DIR / "dr" / "cnpg_operator_drill.sh"
CNPG_DIR = KUSTOMIZE_DIR / "addons" / "cnpg"


def _cluster(docs: list[dict[str, Any]]) -> dict[str, Any]:
    return by_name(docs, "Cluster", "tidal-pg")


def test_helm_cnpg_cluster_is_three_sync_replicas(
    chart_docs: list[dict[str, Any]],
) -> None:
    cluster = _cluster(chart_docs)
    spec = cluster["spec"]
    assert spec["instances"] == 3
    assert spec["minSyncReplicas"] == 1
    assert spec["maxSyncReplicas"] == 1
    assert spec["primaryUpdateStrategy"] == "unsupervised"
    assert spec["primaryUpdateMethod"] == "switchover"
    assert spec["failoverDelay"] == 0
    assert spec["switchoverDelay"] == 60
    assert spec["enablePDB"] is True
    parameters = spec["postgresql"]["parameters"]
    assert parameters["synchronous_commit"] == "remote_apply"
    assert parameters["archive_mode"] == "on"
    assert parameters["max_slot_wal_keep_size"] == "10GB"
    affinity = spec["affinity"]["podAntiAffinity"][
        "preferredDuringSchedulingIgnoredDuringExecution"
    ]
    assert affinity[0]["podAffinityTerm"]["topologyKey"] == "kubernetes.io/hostname"
    assert spec["bootstrap"]["initdb"]["dataChecksums"] is True
    assert spec["backup"]["barmanObjectStore"]["wal"]["encryption"] == "AES256"


def test_helm_pooler_and_scheduled_backups(chart_docs: list[dict[str, Any]]) -> None:
    pooler = by_name(chart_docs, "Pooler", "tidal-pg-pooler")
    assert pooler["spec"]["cluster"]["name"] == "tidal-pg"
    assert pooler["spec"]["instances"] == 2
    assert pooler["spec"]["type"] == "rw"
    assert pooler["spec"]["pgbouncer"]["poolMode"] == "transaction"
    backups = {doc["metadata"]["name"] for doc in by_kind(chart_docs, "ScheduledBackup")}
    assert backups == {"tidal-pg-daily", "tidal-pg-monthly"}
    daily = by_name(chart_docs, "ScheduledBackup", "tidal-pg-daily")
    assert daily["spec"]["method"] == "barmanObjectStore"
    assert daily["spec"]["immediate"] is True
    assert daily["metadata"]["annotations"]["tidal.io/retention-days"] == "30"


def test_kustomize_cnpg_addon_renders_operator_ha(kubectl_bin: str) -> None:
    result = subprocess.run(
        [kubectl_bin, "kustomize", str(CNPG_DIR)],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    docs = [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]
    cluster = _cluster(docs)
    assert cluster["spec"]["instances"] == 3
    assert cluster["spec"]["postgresql"]["parameters"]["synchronous_commit"] == "remote_apply"
    assert cluster["spec"]["minSyncReplicas"] == 1
    pooler = by_name(docs, "Pooler", "tidal-pg-pooler")
    assert pooler["spec"]["pgbouncer"]["parameters"]["max_client_conn"] == "1000"
    assert {doc["metadata"]["name"] for doc in by_kind(docs, "ScheduledBackup")} == {
        "tidal-pg-daily",
        "tidal-pg-monthly",
    }
    operator_values = read_yaml(CNPG_DIR / "operator-values.yaml")
    assert operator_values["replicaCount"] == 2
    assert operator_values["monitoring"]["podMonitorEnabled"] is True


def _run_plan(tmp_path: Path, *args: str) -> subprocess.CompletedProcess[str]:
    # A fake kubectl that fails loudly proves --plan never touches a cluster.
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "kubectl"
    fake.write_text("#!/bin/sh\necho 'kubectl must not run in plan mode' >&2\nexit 99\n")
    fake.chmod(0o755)
    env = {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(tmp_path),
    }
    return subprocess.run(
        ["bash", str(DRILL), "--plan", "--report-dir", str(tmp_path), *args],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
        env=env,
    )


def test_drill_plan_is_offline_and_covers_failover_pitr(tmp_path: Path) -> None:
    result = _run_plan(tmp_path, "--mode", "all")
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert plan["drill"] == "cnpg_operator_failover_pitr"
    assert plan["execution"] == "plan"
    assert plan["cluster"]["instances"] == 3
    assert plan["budgets"] == {
        "rto_seconds": 1800,
        "rpo_seconds": 300,
        "pitr_timeout_seconds": 1800,
    }
    names = [phase["name"] for phase in plan["phases"]]
    assert names == [
        "preflight",
        "write-before-failover",
        "kill-primary",
        "operator-failover",
        "pooler-reconnect",
        "rpo",
        "pitr-backup",
        "pitr-recovery-cluster",
    ]
    assert plan["guards"]["local_execution_allowed"] is False
    assert "helm template" in plan["manifest_validation"][0]

    recovery = next(tmp_path.glob("*-recovery-cluster.json"))
    manifest = json.loads(recovery.read_text(encoding="utf-8"))
    assert manifest["kind"] == "Cluster"
    assert manifest["spec"]["bootstrap"]["recovery"]["source"] == "origin"
    assert manifest["spec"]["externalClusters"][0]["name"] == "origin"


def test_drill_plan_mode_filter_and_budgets(tmp_path: Path) -> None:
    result = _run_plan(
        tmp_path,
        "--mode",
        "pitr",
        "--target-time",
        "2026-11-22T08:00:00Z",
        "--rto-budget-s",
        "600",
        "--rpo-budget-s",
        "60",
    )
    assert result.returncode == 0, result.stderr
    plan = json.loads(result.stdout)
    assert [phase["name"] for phase in plan["phases"]] == [
        "pitr-backup",
        "pitr-recovery-cluster",
    ]
    assert plan["target_time"] == "2026-11-22T08:00:00Z"
    assert plan["budgets"]["rto_seconds"] == 600
    assert plan["budgets"]["rpo_seconds"] == 60
    recovery = next(tmp_path.glob("*-recovery-cluster.json"))
    assert "2026-11-22T08:00:00Z" in recovery.read_text(encoding="utf-8")


def test_drill_execute_requires_explicit_confirmation() -> None:
    result = subprocess.run(
        ["bash", str(DRILL), "--execute", "--kube-context", "prod-1"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    assert "--confirm-production" in result.stderr


def test_drill_script_is_executable_and_documented() -> None:
    assert DRILL.is_file()
    assert DRILL.stat().st_mode & 0o111
    text = DRILL.read_text(encoding="utf-8")
    assert "kubectl -n" not in text or "delete pod" in text
    assert "recoveryTarget" in text
    assert "16 GB" in text
    runbook = (REPO_ROOT / "plans" / "specs" / "07-runbook.md").read_text(
        encoding="utf-8"
    )
    assert "cnpg_operator_drill.sh" in runbook
    assert "operator" in runbook.lower()


def test_cnpg_recovery_example_is_valid_yaml() -> None:
    payload = read_yaml_all(CNPG_DIR / "examples" / "pitr-recovery-cluster.yaml")
    assert payload[0]["kind"] == "Cluster"
    assert payload[0]["spec"]["bootstrap"]["recovery"]["recoveryTarget"]["targetTime"]