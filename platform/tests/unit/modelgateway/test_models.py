"""MGW-T01: request schema and model listing helpers (RED first)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from services.modelgateway.routing import list_models_payload
from services.modelgateway.schemas import ChatCompletionRequest, EndpointConfig


def _payload(**overrides) -> dict:
    data = {
        "model": "deepseek-v4.1-flash-1017",
        "messages": [{"role": "user", "content": "hello"}],
        "temperature": 0.2,
    }
    data.update(overrides)
    return data


def test_chat_request_accepts_extra_fields_and_keeps_them():
    request = ChatCompletionRequest.model_validate(
        _payload(tools=[{"type": "function"}], parallel_tool_calls=False)
    )
    upstream = request.to_upstream_payload()
    assert upstream["tools"] == [{"type": "function"}]
    assert upstream["parallel_tool_calls"] is False


def test_chat_request_strips_tenant_identity_fields():
    request = ChatCompletionRequest.model_validate(
        _payload(tenant="other", user="someone", api_key="sk-evil")
    )
    upstream = request.to_upstream_payload()
    assert "tenant" not in upstream
    assert "user" not in upstream
    assert "api_key" not in upstream


def test_chat_request_accepts_content_blocks_and_stream_flag():
    request = ChatCompletionRequest.model_validate(
        _payload(
            messages=[
                {
                    "role": "user",
                    "content": [{"type": "text", "text": "hi"}],
                }
            ],
            stream=True,
        )
    )
    assert request.stream is True
    assert request.to_upstream_payload()["messages"][0]["content"][0]["text"] == "hi"


@pytest.mark.parametrize(
    "payload",
    [
        {"messages": [{"role": "user", "content": "hi"}]},
        {"model": "m", "messages": []},
        {"model": "m", "messages": [{"content": "hi"}]},
        {"model": "m", "messages": [{"role": "user", "content": None}]},
        {"model": "m", "messages": "not-a-list"},
        {"model": 42, "messages": [{"role": "user", "content": "hi"}]},
    ],
)
def test_chat_request_rejects_invalid_shapes(payload):
    with pytest.raises(PydanticValidationError):
        ChatCompletionRequest.model_validate(payload)


def _endpoint(name: str, models: list[str], enabled: bool = True) -> EndpointConfig:
    return EndpointConfig(
        name=name,
        base_url="https://example.com/v1",
        models=models,
        enabled=enabled,
    )


def test_models_payload_dedupes_and_hides_endpoint_details():
    endpoints = (
        _endpoint("ep-a", ["deepseek-v4.1-flash-1017", "small-model"]),
        _endpoint("ep-b", ["deepseek-v4.1-flash-1017"]),
        _endpoint("ep-off", ["hidden-model"], enabled=False),
    )
    payload = list_models_payload(endpoints, healthy=("ep-a", "ep-b"))

    assert payload["object"] == "list"
    by_id = {item["id"]: item for item in payload["data"]}
    assert set(by_id) == {"deepseek-v4.1-flash-1017", "small-model"}
    assert by_id["deepseek-v4.1-flash-1017"]["owned_by"] == "tidal"
    assert by_id["deepseek-v4.1-flash-1017"]["x_tidal_endpoints"] == ["ep-a", "ep-b"]
    assert "base_url" not in str(payload)
    assert "hidden-model" not in by_id


def test_models_payload_skips_unhealthy_endpoint_labels():
    endpoints = (_endpoint("ep-a", ["m1"]), _endpoint("ep-b", ["m1"]))
    payload = list_models_payload(endpoints, healthy=("ep-b",))
    assert payload["data"][0]["x_tidal_endpoints"] == ["ep-b"]