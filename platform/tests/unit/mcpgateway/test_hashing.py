"""MCP tool identity hashing (support for MCP-T04/T05, RED first)."""

from __future__ import annotations

import hashlib

from services.mcpgateway.hashing import (
    args_hash,
    canonical_json,
    normalize_arguments,
    schema_hash,
    tool_uid,
)


def _tool(**overrides) -> dict:
    tool = {
        "name": "create_issue",
        "description": "Create an issue",
        "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}},
    }
    tool.update(overrides)
    return tool


def test_canonical_json_is_key_sorted_and_utf8():
    raw = canonical_json({"b": 1, "a": "汉"})
    assert raw == '{"a":"汉","b":1}'.encode()
    assert canonical_json({"a": "汉", "b": 1}) == raw


def test_schema_hash_is_stable_and_ignores_extra_fields():
    assert schema_hash(_tool()) == schema_hash(_tool())
    assert schema_hash(_tool()) == schema_hash(_tool(unknown="x"))


def test_description_and_annotations_change_hash():
    base = schema_hash(_tool())
    assert schema_hash(_tool(description="Create an issue (v2)")) != base
    assert schema_hash(_tool(annotations={"readOnlyHint": True})) != base


def test_tool_uid_depends_on_server_name_and_hash():
    digest = schema_hash(_tool())
    uid = tool_uid("github", "create_issue", digest)
    assert len(uid) == 64
    int(uid, 16)
    assert uid == tool_uid("github", "create_issue", digest)
    assert uid != tool_uid("jira", "create_issue", digest)
    assert uid != tool_uid("github", "close_issue", digest)


def test_args_hash_is_order_independent_and_never_mutates_input():
    first = {"b": {"y": 2, "x": 1}, "a": [3, 2, 1]}
    second = {"a": [3, 2, 1], "b": {"x": 1, "y": 2}}
    before = repr(first)
    assert args_hash(first) == args_hash(second)
    assert repr(first) == before
    assert normalize_arguments(first) == first
    assert normalize_arguments(first) is not first


def test_args_hash_changes_with_arguments():
    assert args_hash({"a": 1}) != args_hash({"a": 2})


def test_tool_uid_matches_contract_formula():
    digest = schema_hash(_tool())
    expected = hashlib.sha256(
        f"github\x00create_issue\x00{digest}".encode()
    ).hexdigest()
    assert tool_uid("github", "create_issue", digest) == expected