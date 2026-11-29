"""T-DEP-02: values.schema.json contract (dangerous configs must be rejected)."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import jsonschema
import pytest
import yaml
from conftest import CHART_DIR, helm_render

SCHEMA_PATH = CHART_DIR / "values.schema.json"
VALUES_PATH = CHART_DIR / "values.yaml"


@pytest.fixture(scope="module")
def schema() -> dict:
    return json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def base_values() -> dict:
    return yaml.safe_load(VALUES_PATH.read_text(encoding="utf-8"))


def _validate(schema: dict, values: dict) -> None:
    jsonschema.Draft7Validator(schema).validate(values)


def _invalid(schema: dict, values: dict) -> list[str]:
    validator = jsonschema.Draft7Validator(schema)
    return [
        f"{'/'.join(str(part) for part in error.path)}: {error.message}"
        for error in validator.iter_errors(values)
    ]


def test_default_values_pass(schema: dict, base_values: dict) -> None:
    _validate(schema, base_values)


def test_valid_tag_override_passes(schema: dict, base_values: dict) -> None:
    values = copy.deepcopy(base_values)
    values["images"]["apiserver"]["tag"] = "0.2.0"
    _validate(schema, values)


def _prod(values: dict) -> dict:
    values["global"]["environment"] = "prod"
    return values


@pytest.mark.parametrize(
    "mutate, needle",
    [
        (lambda v: v["images"]["apiserver"].update(tag="latest"), "tag"),
        (lambda v: v["apiserver"]["resources"].pop("requests"), "requests"),
        (lambda v: v["global"].update(environment="qa"), "environment"),
        (lambda v: v["priorityClasses"].update(inference=999), "inference"),
        (lambda v: v["priorityClasses"].update(training=999), "training"),
        (lambda v: v["global"].pop("harborRegistry"), "harborregistry"),
        (lambda v: v["apiserver"].update(replicas=0), "replicas"),
        (lambda v: v["modelGateway"].update(endpoints=[]), "endpoints"),
        (lambda v: _prod(v)["ingress"].update(tls={"enabled": False, "secretName": ""}), "tls"),
        (lambda v: _prod(v)["networkPolicy"].update(enabled=False), "networkpolicy"),
        (lambda v: _prod(v)["serviceMonitor"].update(enabled=False), "servicemonitor"),
        (lambda v: v["images"]["scheduler"].update(tag="", digest=""), "tag"),
    ],
)
def test_invalid_values_rejected(
    schema: dict, base_values: dict, mutate, needle: str
) -> None:
    values = copy.deepcopy(base_values)
    mutate(values)
    errors = _invalid(schema, values)
    assert errors, f"schema accepted dangerous values for {needle}"
    assert any(needle in message.lower() for message in errors), errors


def test_prod_requires_tls_networkpolicy_digest_discipline(
    schema: dict, base_values: dict
) -> None:
    values = copy.deepcopy(base_values)
    values["global"]["environment"] = "prod"
    values["ingress"]["tls"]["enabled"] = False
    values["networkPolicy"]["enabled"] = False
    values["serviceMonitor"]["enabled"] = False
    errors = _invalid(schema, values)
    assert len(errors) >= 3


def test_digest_format(schema: dict, base_values: dict) -> None:
    values = copy.deepcopy(base_values)
    values["images"]["runner"]["digest"] = "sha256:not-a-digest"
    errors = _invalid(schema, values)
    assert errors


def test_helm_rejects_latest_tag(tmp_path: Path, helm_bin: str) -> None:
    _, result = helm_render(
        helm_bin, tmp_path, set_args=("images.apiserver.tag=latest",)
    )
    assert result.returncode != 0
    assert "tag" in (result.stderr + result.stdout).lower()


def test_helm_accepts_prod_safe_values(tmp_path: Path, helm_bin: str) -> None:
    docs, result = helm_render(
        helm_bin,
        tmp_path,
        set_args=(
            "global.environment=prod",
            "ingress.tls.enabled=true",
            "networkPolicy.enabled=true",
            "serviceMonitor.enabled=true",
        ),
    )
    assert result.returncode == 0, result.stderr
    assert docs