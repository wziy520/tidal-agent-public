"""LGTM local stack: compose wiring, Grafana provisioning, live smoke test."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from conftest import COMPOSE_DIR, REPO_ROOT

OBS_DIR = COMPOSE_DIR / "observability"
GRAFANA_DIR = REPO_ROOT / "deploy" / "grafana"
OBS_SERVICES = {
    "victoriametrics",
    "vmalert",
    "loki",
    "tempo",
    "alertmanager",
    "alert-webhook",
    "grafana",
}


def _read_yaml(path: Path) -> dict[str, Any]:
    document = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(document, dict)
    return document


def test_compose_declares_lgtm_profile(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    assert set(services) >= OBS_SERVICES
    for name in OBS_SERVICES:
        assert "observability" in services[name]["profiles"], name
        assert services[name].get("healthcheck", {}).get("test"), name

    # Grafana waits for all three signal stores before starting.
    grafana_deps = services["grafana"]["depends_on"]
    for dependency in ("victoriametrics", "loki", "tempo"):
        assert grafana_deps[dependency]["condition"] == "service_healthy"

    # vmalert evaluates rules against VictoriaMetrics and notifies Alertmanager.
    vmalert_command = " ".join(services["vmalert"]["command"])
    assert "-rule=/etc/vmalert/smoke-rules.yaml" in vmalert_command
    assert "-datasource.url=http://victoriametrics:8428" in vmalert_command
    assert "-notifier.url=http://alertmanager:9093" in vmalert_command
    vmalert_deps = services["vmalert"]["depends_on"]
    assert vmalert_deps["victoriametrics"]["condition"] == "service_healthy"
    assert vmalert_deps["alertmanager"]["condition"] == "service_healthy"


def test_signal_store_configs_present() -> None:
    loki = _read_yaml(OBS_DIR / "loki-config.yaml")
    assert loki["schema_config"]["configs"][0]["schema"] == "v13"
    assert loki["limits_config"]["allow_structured_metadata"] is True

    tempo = _read_yaml(OBS_DIR / "tempo-config.yaml")
    protocols = tempo["distributor"]["receivers"]["otlp"]["protocols"]
    assert protocols["http"]["endpoint"].endswith(":4318")
    assert protocols["grpc"]["endpoint"].endswith(":4317")

    scrape = _read_yaml(OBS_DIR / "scrape.yml")
    jobs = {job["job_name"] for job in scrape["scrape_configs"]}
    assert {
        "tidal-apiserver",
        "tidal-scheduler",
        "tidal-runner",
        "tidal-watchdog",
        "tidal-model-gateway",
        "tidal-mcp-gateway",
    } <= jobs

    rules = _read_yaml(OBS_DIR / "smoke-rules.yaml")
    alerts = {
        rule["alert"]
        for group in rules["groups"]
        for rule in group["rules"]
        if "alert" in rule
    }
    assert "TidalLgtmSmoke" in alerts

    alertmanager = _read_yaml(OBS_DIR / "alertmanager.local.yml")
    assert alertmanager["receivers"][0]["webhook_configs"][0]["url"].startswith(
        "http://alert-webhook:8080"
    )


def test_grafana_provisioning_uses_compose_dns() -> None:
    datasources = _read_yaml(
        GRAFANA_DIR / "provisioning" / "datasources" / "tidal.yaml"
    )
    by_uid = {item["uid"]: item for item in datasources["datasources"]}
    assert set(by_uid) == {"prometheus", "loki", "tempo"}
    assert by_uid["prometheus"]["url"] == "http://victoriametrics:8428"
    assert by_uid["prometheus"]["isDefault"] is True
    assert by_uid["loki"]["url"] == "http://loki:3100"
    assert by_uid["tempo"]["url"] == "http://tempo:3200"

    provider = _read_yaml(
        GRAFANA_DIR / "provisioning" / "dashboards" / "tidal.yaml"
    )
    options = provider["providers"][0]["options"]
    assert options["path"] == "/var/lib/grafana/dashboards"
    dashboards = sorted((GRAFANA_DIR / "dashboards").glob("*.json"))
    assert len(dashboards) >= 6


def test_verify_script_covers_all_signals() -> None:
    script = COMPOSE_DIR / "verify-lgtm.sh"
    assert script.is_file()
    assert os.access(script, os.X_OK), "verify-lgtm.sh must be executable"
    text = script.read_text(encoding="utf-8")
    for marker in (
        "api/v1/import/prometheus",
        "loki/api/v1/push",
        "127.0.0.1:4318/v1/traces",
        "/api/datasources/uid/",
        "/api/datasources/proxy/uid/tempo/api/echo",
        "/api/search?query=TidalAgent",
        "TidalLgtmSmoke",
        "--profile observability",
    ):
        assert marker in text, marker


@pytest.mark.skipif(
    os.environ.get("TIDAL_TEST_LGTM") != "1",
    reason="set TIDAL_TEST_LGTM=1 to run the live LGTM stack smoke test",
)
def test_live_lgtm_stack_end_to_end() -> None:
    env = dict(os.environ)
    result = subprocess.run(
        ["bash", str(COMPOSE_DIR / "verify-lgtm.sh"), "--cleanup"],
        capture_output=True,
        text=True,
        timeout=900,
        check=False,
        env=env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    for marker in (
        "metric visible",
        "log visible",
        "visible via Tempo API",
        "grafana datasource prometheus healthy",
        "dashboards loaded",
        "alert delivered to webhook receiver",
        "PASS",
    ):
        assert marker in result.stdout, marker