"""Deterministic helpers shared by handlers (no I/O except through ctx)."""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from tidal_runtime.canonical import canonical_json, sha256_hex
from tidal_runtime.errors import FatalError

EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
ID_CARD_RE = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
SECRET_RE = re.compile(
    r"(?i)(AKIA[0-9A-Z]{16}|ghp_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{20,}"
    r"|-----BEGIN [A-Z ]*PRIVATE KEY-----)"
)
REDACTED = "[REDACTED]"


def redact_pii(text: str) -> str:
    masked = EMAIL_RE.sub(REDACTED, text)
    masked = PHONE_RE.sub(REDACTED, masked)
    masked = ID_CARD_RE.sub(REDACTED, masked)
    return SECRET_RE.sub(REDACTED, masked)


def mask_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_pii(value)
    if isinstance(value, Mapping):
        return {key: mask_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [mask_value(item) for item in value]
    return value


def slug(value: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", value).strip("_").lower()
    return cleaned or "item"


def truncate(value: str, limit: int) -> str:
    return value if len(value) <= limit else value[: limit - 3] + "..."


def make_patch(target: str, before: str, after: str) -> str:
    if before == after:
        return ""
    diff = difflib.unified_diff(
        before.splitlines(keepends=True),
        after.splitlines(keepends=True),
        fromfile=f"a/{target}",
        tofile=f"b/{target}",
        lineterm="\n",
    )
    return "".join(line if line.endswith("\n") else line + "\n" for line in diff)


def is_valid_unified_diff(text: str) -> bool:
    if not text.strip():
        return False
    lines = text.splitlines()
    has_old = any(line.startswith("--- ") for line in lines)
    has_new = any(line.startswith("+++ ") for line in lines)
    has_hunk = any(line.startswith("@@ ") for line in lines)
    if not (has_old and has_new and has_hunk):
        return False
    for line in lines:
        if line.startswith(("--- ", "+++ ", "@@ ")):
            continue
        if line and line[0] not in " +-\\":
            return False
    return True


async def read_text(ctx: Any, uri: str, *, max_bytes: int = 50 * 1024 * 1024) -> str:
    data = await ctx.objects.get_uri(uri)
    if len(data) > max_bytes:
        raise FatalError("input_too_large")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise FatalError("input_not_utf8") from exc


def parse_jsonl(text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            value = json.loads(stripped)
        except ValueError as exc:
            raise FatalError(f"invalid_jsonl_line_{line_no}") from exc
        if not isinstance(value, dict):
            raise FatalError(f"jsonl_line_not_object_{line_no}")
        rows.append(value)
    return rows


def jsonl_bytes(rows: Iterable[Mapping[str, Any]]) -> bytes:
    return b"".join(
        (canonical_json(dict(row)) + "\n").encode("utf-8") for row in rows
    )


def chunked(values: Sequence[Any], size: int) -> list[Sequence[Any]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def stable_id(*parts: Any) -> str:
    return sha256_hex("|".join(str(part) for part in parts))[:16]


def keyword_score(section: str, text: str) -> int:
    words = {word for word in re.findall(r"\w+", section.lower()) if len(word) > 1}
    haystack = text.lower()
    return sum(haystack.count(word) for word in words)


def sentences(text: str) -> list[str]:
    return [part.strip() for part in re.split(r"[\n。.!?；;]+", text) if part.strip()]