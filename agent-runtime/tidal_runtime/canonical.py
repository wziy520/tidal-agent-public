"""Canonical JSON and hashing shared by checkpoints, patches and manifests.

Floats are rendered as fixed-point strings so a sha256 is reproducible across
languages and platforms (contract: "canonical JSON, no floats").
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

FLOAT_PRECISION = 6


def _normalize(value: Any) -> Any:
    if isinstance(value, float):
        return f"{value:.{FLOAT_PRECISION}f}"
    if isinstance(value, Mapping):
        return {str(key): _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    return value


def canonical_json(payload: Any) -> str:
    return json.dumps(
        _normalize(payload),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_bytes(payload: Any) -> bytes:
    return canonical_json(payload).encode("utf-8")


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def sha256_json(payload: Any) -> str:
    return sha256_hex(canonical_bytes(payload))


def as_list(value: Sequence[Any] | None) -> list[Any]:
    return list(value or [])