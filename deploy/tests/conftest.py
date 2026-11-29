"""Shared fixtures for deployment/loadgen tests.

The suite runs without a Kubernetes cluster.  Helm is used when the binary is
available (``HELM_BIN`` or ``PATH``); otherwise render tests fail with an
explicit reason instead of silently passing.  ``kubectl kustomize`` and
``docker compose config`` are local-only validations.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
PLATFORM_DIR = REPO_ROOT / "platform"
SCRIPTS_DIR = REPO_ROOT / "scripts"
CHART_DIR = REPO_ROOT / "deploy" / "helm" / "tidal-agent"
KUSTOMIZE_DIR = REPO_ROOT / "deploy" / "kustomize"
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"

for path in (str(REPO_ROOT), str(PLATFORM_DIR), str(SCRIPTS_DIR)):
    if path not in sys.path:
        sys.path.insert(0, path)


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", "slow: long-running soak/simulation tests")
    config.addinivalue_line("markers", "cluster: requires a real Kubernetes cluster")


def _find_helm() -> str | None:
    candidates = [
        os.environ.get("HELM_BIN", ""),
        shutil.which("helm") or "",
        "/usr/local/bin/helm",
        "/opt/homebrew/bin/helm",
        "/tmp/helm-dl/darwin-amd64/helm",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


@pytest.fixture(scope="session")
def helm_bin() -> str:
    binary = _find_helm()
    if binary is None:
        pytest.fail(
            "helm binary not found; set HELM_BIN to a helm >=3.14 executable "
            "(chart rendering cannot be verified without it)"
        )
    return binary


@pytest.fixture(scope="session")
def kubectl_bin() -> str:
    binary = shutil.which("kubectl")
    if binary is None:
        pytest.skip("kubectl not installed; kustomize rendering skipped")
    return binary


@pytest.fixture(scope="session")
def chart_docs(helm_bin: str, tmp_path_factory: pytest.TempPathFactory) -> list[dict[str, Any]]:
    """Render the chart with default values once per session."""

    out = tmp_path_factory.mktemp("helm") / "rendered.yaml"
    result = subprocess.run(
        [
            helm_bin,
            "template",
            "tidal-agent",
            str(CHART_DIR),
            "--namespace",
            "tidal-system",
            "--kube-version",
            "1.30.0",
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"helm template failed:\n{result.stderr}"
    out.write_text(result.stdout)
    return [doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)]


@pytest.fixture(scope="session")
def kustomize_docs(kubectl_bin: str) -> dict[str, list[dict[str, Any]]]:
    rendered: dict[str, list[dict[str, Any]]] = {}
    for name in ("base", "overlays/dev", "overlays/staging", "overlays/prod"):
        target = KUSTOMIZE_DIR / name
        result = subprocess.run(
            [kubectl_bin, "kustomize", str(target)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, f"kubectl kustomize {name} failed:\n{result.stderr}"
        rendered[name] = [
            doc for doc in yaml.safe_load_all(result.stdout) if isinstance(doc, dict)
        ]
    return rendered


@pytest.fixture(scope="session")
def compose_config() -> dict[str, Any]:
    docker = shutil.which("docker")
    if docker is None:
        pytest.skip("docker CLI not installed; compose config skipped")
    result = subprocess.run(
        [
            docker,
            "compose",
            "-f",
            str(COMPOSE_DIR / "docker-compose.yml"),
            "--profile",
            "observability",
            "config",
            "--format",
            "json",
        ],
        cwd=str(COMPOSE_DIR),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, f"docker compose config failed:\n{result.stderr}"
    return json.loads(result.stdout)


def helm_render(
    helm_bin: str,
    tmp_path: Path,
    values: dict[str, Any] | None = None,
    set_args: tuple[str, ...] = (),
) -> tuple[list[dict[str, Any]], subprocess.CompletedProcess[str]]:
    command = [
        helm_bin,
        "template",
        "tidal-agent",
        str(CHART_DIR),
        "--namespace",
        "tidal-system",
        "--kube-version",
        "1.30.0",
    ]
    if values is not None:
        values_file = tmp_path / "values.yaml"
        values_file.write_text(yaml.safe_dump(values), encoding="utf-8")
        command.extend(["-f", str(values_file)])
    for item in set_args:
        command.extend(["--set", item])
    result = subprocess.run(
        command, capture_output=True, text=True, timeout=120, check=False
    )
    docs = [
        doc
        for doc in yaml.safe_load_all(result.stdout)
        if isinstance(doc, dict)
    ] if result.returncode == 0 else []
    return docs, result


def by_kind(docs: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [doc for doc in docs if doc.get("kind") == kind]


def by_name(docs: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    matches = [
        doc
        for doc in docs
        if doc.get("kind") == kind and doc.get("metadata", {}).get("name") == name
    ]
    assert matches, f"{kind}/{name} not rendered"
    assert len(matches) == 1, f"duplicate {kind}/{name}"
    return matches[0]


def container_of(deployment: dict[str, Any]) -> dict[str, Any]:
    containers = deployment["spec"]["template"]["spec"]["containers"]
    assert len(containers) == 1
    return containers[0]


def env_map(container: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {entry["name"]: entry for entry in container.get("env", [])}


def env_value(container: dict[str, Any], name: str) -> str | None:
    entry = env_map(container).get(name)
    return None if entry is None else entry.get("value")


def read_yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def read_yaml_all(path: Path) -> list[dict[str, Any]]:
    return [doc for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")) if doc]