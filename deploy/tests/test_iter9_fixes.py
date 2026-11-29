"""Iteration-9 deployment fixes: sandbox image guard, subscription ticker,
compose workflow bundle visibility."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
from conftest import (
    CHART_DIR,
    COMPOSE_DIR,
    REPO_ROOT,
    by_name,
    helm_render,
)


def test_runtime_image_guard_counts_workflow_definitions_recursively() -> None:
    """The wheel keeps mfg/rnd subdirectories; a root glob sees only 15 files."""

    dockerfile = (REPO_ROOT / "agent-runtime" / "Dockerfile").read_text(
        encoding="utf-8"
    )
    assert "rglob(" in dockerfile
    assert not re.search(r"root\.glob\(", dockerfile), (
        "agent-runtime/Dockerfile must use rglob, not a root-only glob"
    )
    assert re.search(r"count\s*>=\s*149", dockerfile)


def test_recursive_count_matches_the_real_wheel_layout(tmp_path: Path) -> None:
    """Reproduce the packaged wheel's root/subdirectory split exactly."""

    source = REPO_ROOT / "agent-runtime" / "workflows"
    root_count = len(list(source.glob("*.yaml")))
    groups = {
        name: len(list((source / name).glob("*.yaml")))
        for name in ("mfg", "rnd")
    }
    total = root_count + sum(groups.values())
    assert total == len(list(source.rglob("*.yaml")))
    assert total >= 150

    root = tmp_path / "tidal_runtime" / "workflows"
    root.mkdir(parents=True)
    for index in range(root_count):
        (root / f"US-{index:03d}.yaml").write_text("id: x\n", encoding="utf-8")
    for group, count in groups.items():
        directory = root / group
        directory.mkdir()
        for index in range(count):
            (directory / f"W-{index:03d}.yaml").write_text(
                "id: y\n", encoding="utf-8"
            )

    assert len(list(root.glob("*.yaml"))) == root_count
    assert len(list(root.rglob("*.yaml"))) == total
    # The fixed assertion accepts the wheel; a root-only guard would reject it.
    assert len(list(root.rglob("*.yaml"))) >= 149
    assert not len(list(root.glob("*.yaml"))) >= 149


@pytest.mark.skipif(
    os.environ.get("TIDAL_VERIFY_IMAGE_BUILD") != "1",
    reason="set TIDAL_VERIFY_IMAGE_BUILD=1 to build the sandbox image",
)
def test_runtime_image_builds_and_contains_150_definitions() -> None:
    """Opt-in real build (CI uses this; the local fast suite skips it)."""

    tag = "tidal-agent-runtime:iteration9-test"
    built = subprocess.run(
        [
            "docker",
            "build",
            "-f",
            "agent-runtime/Dockerfile",
            "-t",
            tag,
            ".",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=1200,
        check=False,
    )
    assert built.returncode == 0, built.stderr[-4000:]
    script = (
        "import pathlib, tidal_runtime; "
        "root = pathlib.Path(tidal_runtime.__file__).parent / 'workflows'; "
        "print(len(list(root.rglob('*.yaml'))))"
    )
    counted = subprocess.run(
        ["docker", "run", "--rm", "--entrypoint", "python", tag, "-c", script],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert counted.returncode == 0, counted.stderr[-2000:]
    assert int(counted.stdout.strip().splitlines()[-1]) >= 150


def test_helm_enables_the_subscription_ticker_by_default(
    chart_docs: list[dict[str, Any]],
) -> None:
    config = by_name(chart_docs, "ConfigMap", "tidal-config")
    raw = config["data"]["TIDAL_SUBSCRIPTION_TICK_S"]
    assert float(raw) > 0, raw


def test_helm_subscription_ticker_can_be_disabled(
    helm_bin: str, tmp_path: Path
) -> None:
    docs, result = helm_render(
        helm_bin,
        tmp_path,
        set_args=("subscription.tickSeconds=0",),
    )
    assert result.returncode == 0, result.stderr
    config = by_name(docs, "ConfigMap", "tidal-config")
    assert float(config["data"]["TIDAL_SUBSCRIPTION_TICK_S"]) == 0


def test_compose_mount_does_not_hide_the_workflow_bundle(
    compose_config: dict[str, Any],
) -> None:
    services = compose_config["services"]
    for name in ("apiserver", "scheduler", "runner", "watchdog"):
        service = services[name]
        environment = service.get("environment", {})
        assert environment.get("TIDAL_WORKFLOW_DIR") == "/app/workflows", name
        targets = {
            mount.get("target"): mount.get("source")
            for mount in service.get("volumes", [])
        }
        assert "/app/workflows" in targets, (name, targets)
        assert str(targets["/app/workflows"]).endswith("agent-runtime/workflows")
    # The live source mount must still be present (dev hot reload).
    assert any(
        mount.get("target") == "/app"
        for mount in services["apiserver"].get("volumes", [])
    )


def test_chart_values_keep_the_ticker_knob_documented() -> None:
    values = (CHART_DIR / "values.yaml").read_text(encoding="utf-8")
    assert "subscription:" in values
    assert "tickSeconds" in values
    compose = (COMPOSE_DIR / "docker-compose.yml").read_text(encoding="utf-8")
    assert "TIDAL_SUBSCRIPTION_TICK_S" in compose