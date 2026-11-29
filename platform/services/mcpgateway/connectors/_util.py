"""Small argument/payload helpers shared by the connector adapters."""

from __future__ import annotations

import base64
import hashlib
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote, unquote

from services.mcpgateway.connectors.base import ConnectorError

_UNSAFE_PATH = re.compile(r"(^/|(?:^|/)\.\.(?:/|$)|\\|//)")


def required_str(
    arguments: Mapping[str, Any], key: str, *, max_length: int = 512
) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ConnectorError("INVALID_ARGUMENT", f"{key} must be a non-empty string")
    if len(value) > max_length:
        raise ConnectorError("INVALID_ARGUMENT", f"{key} exceeds {max_length} characters")
    return value.strip()


def optional_str(
    arguments: Mapping[str, Any],
    key: str,
    *,
    default: str = "",
    max_length: int = 512,
) -> str:
    value = arguments.get(key)
    if value is None:
        return default
    if not isinstance(value, str):
        raise ConnectorError("INVALID_ARGUMENT", f"{key} must be a string")
    if len(value) > max_length:
        raise ConnectorError("INVALID_ARGUMENT", f"{key} exceeds {max_length} characters")
    return value


def bounded_int(
    arguments: Mapping[str, Any],
    key: str,
    *,
    default: int,
    minimum: int,
    maximum: int,
) -> int:
    value = arguments.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConnectorError("INVALID_ARGUMENT", f"{key} must be an integer")
    return min(maximum, max(minimum, value))


def safe_relative_path(value: str, *, max_length: int = 512) -> str:
    path = value.strip()
    if not path or len(path) > max_length or _UNSAFE_PATH.search(path):
        raise ConnectorError("INVALID_ARGUMENT", "path must be a safe relative path")
    return path


def project_path(value: str) -> str:
    """Normalise ``org/repo`` (GitLab path segment or numeric id)."""

    repo = unquote(value.strip())
    if not repo or len(repo) > 512:
        raise ConnectorError("INVALID_ARGUMENT", "repo is not a valid project path")
    if repo.startswith("/") or ".." in repo.split("/"):
        raise ConnectorError("INVALID_ARGUMENT", "repo path is not allowed")
    return repo


def quote_path(value: str) -> str:
    return quote(value, safe="")


def digest_text(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def text_payload(
    data: bytes,
    *,
    limit: int,
    field: str = "content",
    encoding: str = "utf-8",
    total_size: int | None = None,
) -> dict[str, Any]:
    full_size = len(data) if total_size is None else max(total_size, len(data))
    truncated = full_size > limit
    kept = data[:limit]
    try:
        text = kept.decode(encoding)
    except UnicodeDecodeError:
        text = base64.b64encode(kept).decode("ascii")
        encoding = "base64"
    return {
        field: text,
        "encoding": encoding,
        "size": full_size,
        "sha256": digest_text(data),
        "truncated": truncated,
    }


def tail_lines(data: bytes, *, lines: int) -> dict[str, Any]:
    text = data.decode("utf-8", errors="replace")
    rows = text.splitlines()
    kept = rows[-lines:] if lines > 0 else []
    return {
        "lines": kept,
        "returned": len(kept),
        "total_lines": len(rows),
        "truncated": len(kept) < len(rows),
    }


def pick(mapping: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {key: mapping.get(key) for key in keys if key in mapping}


__all__ = [
    "bounded_int",
    "digest_text",
    "optional_str",
    "pick",
    "project_path",
    "quote_path",
    "required_str",
    "safe_relative_path",
    "tail_lines",
    "text_payload",
]