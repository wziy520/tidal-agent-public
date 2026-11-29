"""Iter4-A1: agent Jobs receive the egress proxy as their only egress path."""

from __future__ import annotations

from dataclasses import replace
from urllib.parse import urlsplit

from services.runner.config import RunnerSettings
from services.runner.renders.context import RenderConfig, RenderInput, TrustLevel
from services.runner.renders.job import render_job
from tests.conftest import make_task, make_tenant
from tests.unit.runner.conftest import FIXED_NOW, TASK_ID

IMAGE = "registry.internal/tidal/agent-runtime@sha256:" + "a" * 64
PROXY = "http://egress-gateway.tidal-system:8443"


def _input(config: RenderConfig | None = None) -> RenderInput:
    task = make_task(id=TASK_ID, tenant_id="10086", owner_uid="u-10086")
    tenant = make_tenant(
        id="10086",
        owner_uid="u-10086",
        namespace="tidal-u-10086",
        created_at=FIXED_NOW,
    )
    return RenderInput(
        task=task,
        tenant=tenant,
        config=config or RenderConfig(image=IMAGE),
        job_name=f"tidal-{TASK_ID}",
        now=FIXED_NOW,
        trust_level=TrustLevel.UNTRUSTED,
        checkpoint_prefix=f"s3://tidal-artifacts/tenants/10086/{TASK_ID}/checkpoints/",
    )


def _env(job: dict) -> dict[str, str]:
    container = job["spec"]["template"]["spec"]["containers"][0]
    return {item["name"]: item["value"] for item in container["env"]}


def test_job_env_injects_http_proxy_when_configured() -> None:
    inp = _input(
        replace(
            RenderConfig(image=IMAGE),
            egress_proxy_url=PROXY,
            egress_no_proxy="model-gateway.tidal-system,mcp-gateway.tidal-system",
        )
    )
    env = _env(render_job(inp))
    parsed = urlsplit(env["HTTP_PROXY"])
    assert parsed.hostname == "egress-gateway.tidal-system"
    assert parsed.port == 8443
    assert parsed.username == "u-10086"
    assert parsed.password == f"10086:{TASK_ID}"
    assert parsed.path == ""
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"]
    assert env["http_proxy"] == env["HTTP_PROXY"]
    assert env["https_proxy"] == env["HTTPS_PROXY"]
    assert "model-gateway.tidal-system" in env["NO_PROXY"]
    assert env["NO_PROXY"] == env["no_proxy"]


def test_job_env_has_no_proxy_when_unconfigured() -> None:
    env = _env(render_job(_input()))
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env


def test_runner_settings_default_to_the_egress_gateway() -> None:
    config = RunnerSettings(image=IMAGE).render_config()
    assert config.egress_proxy_url == PROXY
    assert "model-gateway.tidal-system" in config.egress_no_proxy
    assert ".svc" in config.egress_no_proxy


def test_runner_settings_can_disable_proxy_explicitly() -> None:
    settings = RunnerSettings(image=IMAGE, egress_proxy_url="", egress_no_proxy="")
    assert settings.render_config().egress_proxy_url == ""