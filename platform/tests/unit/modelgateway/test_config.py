"""MGW-T01: endpoint configuration parsing (RED first)."""

from __future__ import annotations

import json

import pytest

from services.modelgateway.config import (
    DEFAULT_ENDPOINT_NAME,
    EndpointSet,
    ModelGatewaySettings,
    load_endpoint_set,
)
from services.modelgateway.schemas import EndpointConfig
from tidal.errors import ValidationError


def _settings(**overrides) -> ModelGatewaySettings:
    data = {"dev_auth_secret": "secret"}
    data.update(overrides)
    return ModelGatewaySettings(**data)


def _json_endpoints(*entries: dict) -> str:
    return json.dumps({"endpoints": list(entries)})


def _entry(**overrides) -> dict:
    data = {
        "name": "deepseek-v4.1-flash-1017",
        "base_url": "http://vllm-deepseek.tidal-inference.svc:8000/v1",
        "api_key_env": "TIDAL_UPSTREAM_DEEPSEEK_V41_KEY",
        "models": ["deepseek-v4.1-flash-1017"],
        "weight": 100,
    }
    data.update(overrides)
    return data


def test_default_endpoint_set_uses_placeholder_name():
    endpoint_set = load_endpoint_set(_settings(), environ={})

    assert isinstance(endpoint_set, EndpointSet)
    assert len(endpoint_set.endpoints) == 1
    endpoint = endpoint_set.endpoints[0]
    assert endpoint.name == DEFAULT_ENDPOINT_NAME == "deepseek-v4.1-flash-1017"
    assert list(endpoint.models) == ["deepseek-v4.1-flash-1017"]
    assert endpoint.mock is True
    assert endpoint.enabled is True
    assert endpoint_set.missing_api_key_envs == ()
    assert endpoint_set.is_mock is True


def test_parse_two_endpoints_and_alias():
    raw = json.dumps(
        {
            "endpoints": [
                _entry(),
                _entry(
                    name="deepseek-v4.1-flash-1017-b",
                    base_url="https://vllm-b.example.com/v1",
                    weight=50,
                ),
            ],
            "model_aliases": {"default": "deepseek-v4.1-flash-1017"},
        }
    )
    endpoint_set = load_endpoint_set(
        _settings(endpoints=raw, allow_http=True),
        environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "sk-test"},
    )

    assert [e.name for e in endpoint_set.endpoints] == [
        "deepseek-v4.1-flash-1017",
        "deepseek-v4.1-flash-1017-b",
    ]
    assert endpoint_set.model_aliases["default"] == "deepseek-v4.1-flash-1017"
    assert all(e.enabled for e in endpoint_set.endpoints)


def test_missing_api_key_disables_endpoint_without_failing_startup():
    raw = _json_endpoints(
        _entry(),
        _entry(name="backup", base_url="https://backup.example.com/v1", api_key_env=None),
    )
    endpoint_set = load_endpoint_set(_settings(endpoints=raw, allow_http=True), environ={})

    assert endpoint_set.endpoints[0].enabled is False
    assert endpoint_set.endpoints[1].enabled is True
    assert "TIDAL_UPSTREAM_DEEPSEEK_V41_KEY" in endpoint_set.missing_api_key_envs


def test_http_upstream_rejected_without_allow_http():
    with pytest.raises(ValidationError):
        load_endpoint_set(
            _settings(endpoints=_json_endpoints(_entry()), allow_http=False),
            environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "k"},
        )


def test_http_upstream_allowed_for_cluster_vllm():
    endpoint_set = load_endpoint_set(
        _settings(endpoints=_json_endpoints(_entry()), allow_http=True),
        environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "k"},
    )
    assert endpoint_set.endpoints[0].base_url.startswith("http://")


@pytest.mark.parametrize(
    "overrides",
    [
        {"name": "Bad_Name"},
        {"name": "-leading"},
        {"base_url": "ftp://example.com/v1"},
        {"base_url": "https://user:pass@example.com/v1"},
        {"base_url": "https://example.com/v1?x=1"},
        {"base_url": "https://example.com/v1#frag"},
        {"weight": 0},
        {"weight": -1},
        {"models": []},
    ],
)
def test_invalid_endpoint_fields_fail_fast(overrides):
    with pytest.raises(ValidationError):
        load_endpoint_set(
            _settings(endpoints=_json_endpoints(_entry(**overrides)), allow_http=True),
            environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "k"},
        )


def test_duplicate_endpoint_name_fails_fast():
    raw = _json_endpoints(_entry(), _entry(base_url="https://b.example.com/v1"))
    with pytest.raises(ValidationError):
        load_endpoint_set(
            _settings(endpoints=raw, allow_http=True),
            environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "k"},
        )


def test_duplicate_model_per_endpoint_fails_fast():
    raw = _json_endpoints(_entry(models=["m", "m"]))
    with pytest.raises(ValidationError):
        load_endpoint_set(
            _settings(endpoints=raw, allow_http=True),
            environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "k"},
        )


def test_invalid_json_fails_fast():
    with pytest.raises(ValidationError):
        load_endpoint_set(_settings(endpoints="{not json"), environ={})


def test_endpoint_config_never_holds_secret_value():
    endpoint = EndpointConfig(
        name="ep",
        base_url="https://example.com/v1",
        api_key_env="SOME_KEY",
        models=["m"],
    )
    dumped = endpoint.model_dump()
    assert "api_key" not in dumped
    assert "SOME_KEY" in json.dumps(dumped)  # variable name only
    assert endpoint.model_copy is not None


def test_config_file_json(tmp_path):
    path = tmp_path / "endpoints.json"
    path.write_text(json.dumps({"endpoints": [_entry()]}))
    endpoint_set = load_endpoint_set(
        _settings(config_file=str(path), allow_http=True),
        environ={"TIDAL_UPSTREAM_DEEPSEEK_V41_KEY": "k"},
    )
    assert endpoint_set.endpoints[0].name == "deepseek-v4.1-flash-1017"


def test_config_file_yaml(tmp_path):
    path = tmp_path / "endpoints.yaml"
    path.write_text(
        "endpoints:\n"
        "  - name: yaml-endpoint\n"
        "    base_url: https://yaml.example.com/v1\n"
        "    models: [m1]\n"
        "    weight: 1\n"
        "model_aliases:\n"
        "  default: m1\n"
    )
    endpoint_set = load_endpoint_set(_settings(config_file=str(path)), environ={})
    assert endpoint_set.endpoints[0].name == "yaml-endpoint"
    assert endpoint_set.model_aliases == {"default": "m1"}


def test_mock_settings_mark_all_endpoints_mock():
    endpoint_set = load_endpoint_set(
        _settings(
            endpoints=_json_endpoints(_entry()),
            allow_http=True,
            mock=True,
        ),
        environ={},
    )
    assert endpoint_set.endpoints[0].enabled is True
    assert endpoint_set.endpoints[0].mock is True


def test_enabled_endpoints_accessor():
    raw = _json_endpoints(
        _entry(),
        _entry(name="no-key", base_url="https://b.example.com/v1", api_key_env=None),
    )
    endpoint_set = load_endpoint_set(_settings(endpoints=raw, allow_http=True), environ={})
    assert [e.name for e in endpoint_set.enabled_endpoints()] == ["no-key"]
    assert endpoint_set.endpoint_by_name("no-key") is not None
    assert endpoint_set.endpoint_by_name("missing") is None