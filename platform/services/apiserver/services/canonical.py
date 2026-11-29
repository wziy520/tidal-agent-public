"""Reproducible canonical JSON and hashing helpers (Spec 04 section 12.2).

The same value must always produce the same bytes: sorted keys, compact
separators, ASCII escapes, millisecond UTC timestamps and fixed six-decimal
floats.  Used for idempotency fingerprints and MCP parameter hashes.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel

from tidal.errors import ValidationError

FLOAT_PRECISION = 6


def utc_iso_millis(value: datetime) -> str:
    """Format ``value`` as ``YYYY-MM-DDTHH:MM:SS.mmmZ`` in UTC."""

    moment = value.astimezone(UTC)
    return f"{moment:%Y-%m-%dT%H:%M:%S}.{moment.microsecond // 1000:03d}Z"


def _normalize(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Enum):
        return _normalize(value.value)
    if isinstance(value, datetime):
        return utc_iso_millis(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValidationError("canonical JSON rejects NaN/Infinity")
        return f"{value:.{FLOAT_PRECISION}f}"
    if isinstance(value, int):
        return value
    if isinstance(value, BaseModel):
        return _normalize(value.model_dump(mode="json"))
    if isinstance(value, dict):
        return {str(key): _normalize(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_normalize(item) for item in value]
    if isinstance(value, (str, bytes)):
        return value.decode() if isinstance(value, bytes) else value
    return str(value)


def canonical_json(value: Any) -> str:
    """Return canonical JSON text for ``value``."""

    normalized = _normalize(value)
    try:
        return json.dumps(
            normalized,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:  # pragma: no cover - defensive
        raise ValidationError(f"value is not canonicalisable: {exc}") from exc


def sha256_hex(value: Any) -> str:
    """Hash ``value`` after canonicalisation."""

    return hashlib.sha256(canonical_json(value).encode()).hexdigest()