"""E5-T2/T3/T5: PG HA, backups/WAL, Redis Sentinel and MinIO erasure coding."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from conftest import CHART_DIR, by_kind, by_name, helm_render

HA_VALUES = {
    "postgresql": {
        "ha": {
            "enabled": True,
            "replicas": 3,
            "pooler": {"enabled": True},
        }
    },
    "backup": {
        "enabled": True,
        "bucket": "tidal-backup",
        "endpointURL": "https://s3.internal",
        "existingSecret": "tidal-backup-s3",
    },
    "redis": {"ha": {"enabled": True}, "sentinel": {"enabled": True}},
    "minio": {"erasure": {"enabled": True}},
}


def _render_ha(tmp_path: Path, helm_bin: str) -> list[dict[str, Any]]:
    docs, result = helm_render(helm_bin, tmp_path, values=HA_VALUES)
    assert result.returncode == 0, result.stderr
    return docs


def test_ha_defaults_render_ha_and_backups(
    chart_docs: list[dict[str, Any]]
) -> None:
    """ADR-015: a default `helm install` must not be a single point."""

    kinds = {doc["kind"] for doc in chart_docs}
    assert "Cluster" in kinds
    assert "Pooler" in kinds
    assert "ScheduledBackup" in kinds
    assert "StatefulSet" in kinds

    cluster = by_name(chart_docs, "Cluster", "tidal-pg")
    assert cluster["spec"]["instances"] == 3
    assert cluster["spec"]["minSyncReplicas"] == 1
    pooler = by_name(chart_docs, "Pooler", "tidal-pg-pooler")
    assert pooler["spec"]["instances"] == 2

    scheduled = {
        doc["metadata"]["name"] for doc in by_kind(chart_docs, "ScheduledBackup")
    }
    assert scheduled == {"tidal-pg-daily", "tidal-pg-monthly"}

    redis = by_name(chart_docs, "StatefulSet", "tidal-redis")
    assert redis["spec"]["replicas"] == 3
    minio = by_name(chart_docs, "StatefulSet", "tidal-minio")
    assert minio["spec"]["replicas"] == 4

    values = yaml.safe_load((CHART_DIR / "values.yaml").read_text(encoding="utf-8"))
    assert values["backup"]["enabled"] is True
    assert values["backup"]["retentionDays"] == 30
    assert values["backup"]["monthlyRetentionDays"] == 90
    assert values["postgresql"]["ha"]["enabled"] is True
    assert values["postgresql"]["ha"]["replicas"] == 3
    assert values["redis"]["ha"]["enabled"] is True
    assert values["redis"]["sentinel"]["enabled"] is True
    assert values["minio"]["erasure"]["enabled"] is True
    assert values["dr"]["rtoMinutes"] == 30
    assert values["dr"]["rpoMinutes"] == 5


def test_pg_cluster_sync_replication_and_pooler(
    tmp_path: Path, helm_bin: str
) -> None:
    docs = _render_ha(tmp_path, helm_bin)
    cluster = by_name(docs, "Cluster", "tidal-pg")
    assert cluster["apiVersion"] == "postgresql.cnpg.io/v1"
    spec = cluster["spec"]
    assert spec["instances"] == 3
    assert spec["minSyncReplicas"] == 1
    assert spec["postgresql"]["parameters"]["synchronous_commit"] == "remote_apply"
    store = spec["backup"]["barmanObjectStore"]
    assert store["destinationPath"].startswith("s3://tidal-backup")
    assert store["wal"]["encryption"] == "AES256"
    assert spec["backup"]["retentionPolicy"] == "30d"
    assert spec["storage"]["size"]

    pooler = by_name(docs, "Pooler", "tidal-pg-pooler")
    assert pooler["spec"]["cluster"]["name"] == "tidal-pg"
    assert pooler["spec"]["instances"] == 2
    assert pooler["spec"]["type"] == "rw"
    assert pooler["spec"]["pgbouncer"]["poolMode"] == "transaction"


def test_daily_and_monthly_backups_and_wal_check(
    tmp_path: Path, helm_bin: str
) -> None:
    docs = _render_ha(tmp_path, helm_bin)
    scheduled = {
        doc["metadata"]["name"]: doc for doc in by_kind(docs, "ScheduledBackup")
    }
    assert set(scheduled) == {"tidal-pg-daily", "tidal-pg-monthly"}
    daily = scheduled["tidal-pg-daily"]["spec"]
    monthly = scheduled["tidal-pg-monthly"]["spec"]
    assert daily["schedule"] == "0 2 * * *"
    assert monthly["schedule"] == "0 3 1 * *"
    assert daily["cluster"]["name"] == "tidal-pg"
    assert daily["method"] == "barmanObjectStore"
    assert monthly["method"] == "barmanObjectStore"

    script = by_name(docs, "ConfigMap", "tidal-wal-archive-check")["data"]["check.sh"]
    assert "pg_stat_archiver" in script
    assert "wal_archive_lag_seconds" in script
    assert "exit 1" in script

    cron = by_name(docs, "CronJob", "tidal-wal-archive-check")
    container = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"][
        "containers"
    ][0]
    env = {entry["name"]: entry for entry in container["env"]}
    assert env["TIDAL_WAL_MAX_LAG_SECONDS"]["value"] == "900"
    assert env["TIDAL_PG_DSN"]["valueFrom"]["secretKeyRef"]["name"] == "tidal-platform"


def test_backup_and_dr_config_contract(
    tmp_path: Path, helm_bin: str
) -> None:
    docs = _render_ha(tmp_path, helm_bin)
    data = by_name(docs, "ConfigMap", "tidal-ha-config")["data"]
    assert data["TIDAL_BACKUP_BUCKET"] == "tidal-backup"
    assert data["TIDAL_BACKUP_KMS_KEY_REF"]
    assert data["TIDAL_DR_RTO_MINUTES"] == "30"
    assert data["TIDAL_DR_RPO_MINUTES"] == "5"
    assert data["TIDAL_ALERT_RUNBOOK_BASE_URL"].startswith("https://")
    assert data["TIDAL_PG_SYNC_COMMIT"] == "remote_apply"
    assert data["TIDAL_PG_RETRY_MAX_BACKOFF_S"] == "30"


def test_redis_sentinel_aof_statefulset(tmp_path: Path, helm_bin: str) -> None:
    docs = _render_ha(tmp_path, helm_bin)
    stateful = by_name(docs, "StatefulSet", "tidal-redis")
    assert stateful["spec"]["replicas"] == 3
    pod_spec = stateful["spec"]["template"]["spec"]
    container_names = {item["name"] for item in pod_spec["containers"]}
    assert {"redis", "sentinel"} <= container_names
    redis_conf = by_name(docs, "ConfigMap", "tidal-redis-config")["data"]
    assert "appendonly yes" in redis_conf["redis.conf"]
    assert "appendfsync everysec" in redis_conf["redis.conf"]
    sentinel_conf = redis_conf["sentinel.conf"]
    assert "sentinel monitor" in sentinel_conf
    assert "sentinel failover-timeout" in sentinel_conf


def test_minio_erasure_versioning_and_object_lock(
    tmp_path: Path, helm_bin: str
) -> None:
    docs = _render_ha(tmp_path, helm_bin)
    stateful = by_name(docs, "StatefulSet", "tidal-minio")
    assert stateful["spec"]["replicas"] == 4

    script = by_name(docs, "ConfigMap", "tidal-minio-init")["data"]["init.sh"]
    assert "mc version enable" in script
    assert "mc retention set --default GOVERNANCE 90d" in script
    assert "tidal-audit" in script

    init_job = by_name(docs, "Job", "tidal-minio-init")
    assert "helm.sh/hook" in init_job["metadata"]["annotations"]