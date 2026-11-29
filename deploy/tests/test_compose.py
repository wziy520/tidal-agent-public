"""T-DEP-07: docker-compose local stack contract."""

from __future__ import annotations

from typing import Any

from conftest import COMPOSE_DIR

APP_SERVICES = {
    "apiserver": 8000,
    "scheduler": 8001,
    "runner": 8002,
    "watchdog": 8003,
    "model-gateway": 8004,
    "mcp-gateway": 8005,
    "console": 5173,
}
INFRA_SERVICES = {"pg", "redis", "minio", "minio-init", "mailpit"}
OBS_SERVICES = {
    "victoriametrics",
    "vmalert",
    "loki",
    "tempo",
    "alertmanager",
    "alert-webhook",
    "grafana",
}


def _published_ports(service: dict[str, Any]) -> set[int]:
    return {int(port["published"]) for port in service.get("ports", [])}


def test_all_services_present(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    assert set(services) == APP_SERVICES.keys() | INFRA_SERVICES | OBS_SERVICES
    assert len(services) == 19
    for name in OBS_SERVICES:
        assert "observability" in services[name].get("profiles", []), name


def test_observability_ports(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    assert {8428} <= _published_ports(services["victoriametrics"])
    assert {8880} <= _published_ports(services["vmalert"])
    assert {3100} <= _published_ports(services["loki"])
    assert {3200, 4317, 4318} <= _published_ports(services["tempo"])
    assert {9093} <= _published_ports(services["alertmanager"])
    assert {33000} <= _published_ports(services["grafana"])
    assert {18080} <= _published_ports(services["alert-webhook"])


def test_ports(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    for name, port in APP_SERVICES.items():
        assert port in _published_ports(services[name]), name
    assert {5432} <= _published_ports(services["pg"])
    assert {6379} <= _published_ports(services["redis"])
    assert {9000, 9001} <= _published_ports(services["minio"])


def test_healthchecks(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    for name in ("pg", "redis", "minio", *APP_SERVICES):
        assert services[name].get("healthcheck", {}).get("test"), name
    for name, service in services.items():
        if name == "minio-init":
            continue
        assert service.get("healthcheck", {}).get("test"), f"{name} missing healthcheck"


def test_dependency_order(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    assert services["minio-init"]["depends_on"]["minio"]["condition"] == (
        "service_healthy"
    )
    apiserver_deps = services["apiserver"]["depends_on"]
    for dependency in ("pg", "redis", "minio"):
        assert apiserver_deps[dependency]["condition"] == "service_healthy"
    assert apiserver_deps["minio-init"]["condition"] == (
        "service_completed_successfully"
    )
    for name in (
        "scheduler",
        "runner",
        "watchdog",
        "model-gateway",
        "mcp-gateway",
        "console",
    ):
        assert services[name]["depends_on"]["apiserver"]["condition"] == (
            "service_healthy"
        ), name


def test_images_not_latest(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    for name, service in services.items():
        image = service.get("image", "")
        assert not image.endswith(":latest"), name
        if name in APP_SERVICES and name != "console":
            assert service.get("build"), f"{name} should build locally"


def test_hot_reload_and_migration(compose_config: dict[str, Any]) -> None:
    services = compose_config["services"]
    apiserver_command = " ".join(services["apiserver"]["command"])
    assert "alembic" in apiserver_command
    assert "--reload" in apiserver_command
    for name in ("model-gateway", "mcp-gateway"):
        assert "--reload" in " ".join(services[name]["command"]), name


def test_compose_support_files() -> None:
    assert (COMPOSE_DIR / "Dockerfile").is_file()
    env_example = (COMPOSE_DIR / ".env.example").read_text(encoding="utf-8")
    for key in (
        "TIDAL_DEV_AUTH_SECRET",
        "TIDAL_PG_DSN",
        "TIDAL_REDIS_URL",
        "TIDAL_S3_ENDPOINT",
        "TIDAL_MGW_MOCK",
    ):
        assert key in env_example, key