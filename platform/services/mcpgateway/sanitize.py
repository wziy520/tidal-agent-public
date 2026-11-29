"""Tool-result sanitisation: untrusted wrapping, redaction and truncation.

The upstream result is untrusted data; we never execute it, only frame it and
strip secrets/controls so the client model can see a clear trust boundary.
Inputs are deep-copied: the original result object is never mutated.
"""

from __future__ import annotations

import copy
import json
import re
from dataclasses import dataclass
from typing import Any

DEFAULT_MAX_BYTES = 1_048_576
DEFAULT_MAX_CHARS = 200_000

_REDACTIONS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("aws_key", re.compile(r"AKIA[0-9A-Z]{16}")),
    ("github_token", re.compile(r"\bgh[pous]_[A-Za-z0-9]{20,}")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_\-]{16,}")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "jwt",
        re.compile(r"\beyJ[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+\.[A-Za-z0-9_\-]+"),
    ),
)
_CONTROL_RE = re.compile(
    "[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​‌‍﻿‪-‮]"
)
_SUSPICIOUS_RE = re.compile(
    r"ignore\s+(?:all\s+)?previous\s+instructions|system:|you\s+must\s+call",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Sanitized:
    redactions: int = 0
    redaction_types: tuple[str, ...] = ()
    suspicious_patterns: int = 0
    truncated: bool = False


def sanitize_result(
    result: dict[str, Any],
    *,
    server: str,
    tool: str,
    tool_uid: str,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_chars: int = DEFAULT_MAX_CHARS,
) -> dict[str, Any]:
    """Return a sanitised copy of a JSON-RPC ``tools/call`` result."""

    data = copy.deepcopy(result)
    stats = _sanitize_document(data, server=server, tool=tool, tool_uid=tool_uid,
                               max_chars=max_chars)
    truncated = stats.truncated
    meta = data.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    data["_meta"] = {
        **meta,
        "tidal": {
            "untrusted": True,
            "redactions": stats.redactions,
            "redaction_types": list(stats.redaction_types),
            "suspicious_patterns": stats.suspicious_patterns,
            "truncated": truncated,
        },
    }
    data, truncated = _fit_bytes(data, max_bytes, truncated)
    if truncated:
        data["_meta"]["tidal"]["truncated"] = True
    return data


def _sanitize_document(
    data: dict[str, Any], *, server: str, tool: str, tool_uid: str, max_chars: int
) -> Sanitized:
    redactions = 0
    types: set[str] = set()
    suspicious = 0
    truncated = False
    content = data.get("content")
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str):
                continue
            cleaned, found, found_types, sus = _sanitize_text(text)
            redactions += found
            types.update(found_types)
            suspicious += sus
            wrapped = _wrap(cleaned, server=server, tool=tool, tool_uid=tool_uid)
            if len(wrapped) > max_chars:
                wrapped = wrapped[: max_chars - len("</untrusted_tool_result>")] + (
                    "</untrusted_tool_result>"
                )
                truncated = True
            block["text"] = wrapped
    structured = data.get("structuredContent")
    if isinstance(structured, dict):
        data["structuredContent"], extra = _sanitize_structured(structured)
        redactions += extra.redactions
        types.update(extra.redaction_types)
        suspicious += extra.suspicious_patterns
    return Sanitized(redactions, tuple(sorted(types)), suspicious, truncated)


def _sanitize_structured(value: Any) -> tuple[Any, Sanitized]:
    redactions = 0
    types: set[str] = set()
    suspicious = 0
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            clean, stats = _sanitize_structured(item)
            result[key] = clean
            redactions += stats.redactions
            types.update(stats.redaction_types)
            suspicious += stats.suspicious_patterns
        return result, Sanitized(redactions, tuple(sorted(types)), suspicious)
    if isinstance(value, list):
        items = []
        for item in value:
            clean, stats = _sanitize_structured(item)
            items.append(clean)
            redactions += stats.redactions
            types.update(stats.redaction_types)
            suspicious += stats.suspicious_patterns
        return items, Sanitized(redactions, tuple(sorted(types)), suspicious)
    if isinstance(value, str):
        cleaned, found, found_types, sus = _sanitize_text(value)
        return cleaned, Sanitized(found, tuple(sorted(found_types)), sus)
    return value, Sanitized()


def sanitize_text(text: str) -> tuple[str, Sanitized]:
    """Redact secrets/controls from arbitrary text (non-``result`` payloads)."""

    cleaned, found, found_types, suspicious = _sanitize_text(text)
    return cleaned, Sanitized(found, tuple(sorted(found_types)), suspicious)


def redact_document(value: Any) -> tuple[Any, Sanitized]:
    """Recursively redact every string in an arbitrary JSON document."""

    return _sanitize_structured(value)


def wrap_untrusted_text(text: str, *, server: str, tool: str, tool_uid: str) -> str:
    """Frame arbitrary text as untrusted tool output."""

    return _wrap(text, server=server, tool=tool, tool_uid=tool_uid)


def _sanitize_text(text: str) -> tuple[str, int, set[str], int]:
    redactions = 0
    types: set[str] = set()
    cleaned = text
    for name, pattern in _REDACTIONS:
        cleaned, count = pattern.subn(f"[REDACTED:{name}]", cleaned)
        if count:
            redactions += count
            types.add(name)
    suspicious = len(_SUSPICIOUS_RE.findall(cleaned))
    cleaned = _CONTROL_RE.sub("", cleaned)
    return cleaned, redactions, types, suspicious


def _wrap(text: str, *, server: str, tool: str, tool_uid: str) -> str:
    safe_server = _escape_attr(server)
    safe_tool = _escape_attr(tool)
    safe_uid = _escape_attr(tool_uid)
    return (
        f'<untrusted_tool_result server="{safe_server}" tool="{safe_tool}" '
        f'tool_uid="{safe_uid}">{text}</untrusted_tool_result>'
    )


def _escape_attr(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace('"', "&quot;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


def _serialized_size(data: dict[str, Any]) -> int:
    return len(
        json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    )


def _fit_bytes(
    data: dict[str, Any], max_bytes: int, truncated: bool
) -> tuple[dict[str, Any], bool]:
    if _serialized_size(data) <= max_bytes:
        return data, truncated
    truncated = True
    text_blocks = [
        block
        for block in data.get("content") or []
        if isinstance(block, dict) and block.get("type") == "text"
    ]
    for _ in range(32):
        size = _serialized_size(data)
        if size <= max_bytes:
            break
        if not text_blocks:
            data.pop("structuredContent", None)
            continue
        longest = max(text_blocks, key=lambda block: len(str(block.get("text", ""))))
        current = str(longest.get("text", ""))
        if len(current) <= 1:
            text_blocks.remove(longest)
            continue
        longest["text"] = current[: len(current) // 2]
    return data, truncated