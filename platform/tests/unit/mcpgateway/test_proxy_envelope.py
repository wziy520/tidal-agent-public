"""MCP-T03: JSON-RPC envelope validation and local methods (RED first)."""

from __future__ import annotations

import json

import pytest

from services.mcpgateway.errors import (
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    JsonRpcError,
)
from services.mcpgateway.schemas import parse_rpc_request


def _parse(payload) -> object:
    raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return parse_rpc_request(raw)


def test_parse_valid_request_and_notification():
    request = _parse({"jsonrpc": "2.0", "id": "abc", "method": "ping"})
    assert request.request_id == "abc"
    assert request.notification is False
    assert request.params == {}

    notification = _parse(
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}}
    )
    assert notification.notification is True


def test_invalid_json_is_parse_error():
    with pytest.raises(JsonRpcError) as exc:
        _parse(b"{not json")
    assert exc.value.code == PARSE_ERROR


def test_batch_requests_rejected():
    with pytest.raises(JsonRpcError) as exc:
        _parse([{"jsonrpc": "2.0", "id": 1, "method": "ping"}])
    assert exc.value.code == INVALID_REQUEST


@pytest.mark.parametrize(
    "payload",
    [
        {"id": 1, "method": "ping"},
        {"jsonrpc": "1.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 1},
        {"jsonrpc": "2.0", "id": 1, "method": ""},
        {"jsonrpc": "2.0", "id": 1, "method": "ping", "params": []},
        {"jsonrpc": "2.0", "id": {"bad": True}, "method": "ping"},
    ],
)
def test_invalid_envelopes_rejected(payload):
    with pytest.raises(JsonRpcError) as exc:
        _parse(payload)
    assert exc.value.code == INVALID_REQUEST


def test_error_serialisation_contains_no_stacktrace():
    error = JsonRpcError(METHOD_NOT_FOUND, data={"code": "X"})
    body = error.to_dict("req-1")
    assert body == {
        "jsonrpc": "2.0",
        "id": "req-1",
        "error": {"code": METHOD_NOT_FOUND, "message": "method not found", "data": {"code": "X"}},
    }