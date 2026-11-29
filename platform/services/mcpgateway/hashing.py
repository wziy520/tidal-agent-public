"""Canonical hashing for tool pinning and argument approvals (spec 2.5)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

HASHED_TOOL_KEYS = ("name", "description", "inputSchema", "outputSchema", "annotations")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")


def normalize_arguments(arguments: dict[str, Any]) -> dict[str, Any]:
    """Deep copy with deterministic ordering at every level (pure)."""

    return json.loads(json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str))


def schema_hash(tool: dict[str, Any]) -> str:
    doc = {key: tool.get(key) for key in HASHED_TOOL_KEYS if tool.get(key) is not None}
    return hashlib.sha256(canonical_json(doc)).hexdigest()


def tool_uid(server: str, tool_name: str, s_hash: str) -> str:
    material = f"{server}\x00{tool_name}\x00{s_hash}".encode()
    return hashlib.sha256(material).hexdigest()


def args_hash(arguments: dict[str, Any]) -> str:
    return hashlib.sha256(canonical_json(normalize_arguments(arguments))).hexdigest()