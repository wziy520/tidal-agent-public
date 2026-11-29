"""Lightweight DLP for the egress chokepoint (secrets and PII)."""

from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict

__all__ = ["DlpFinding", "redact", "scan_bytes", "scan_text"]


class DlpFinding(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: str
    offset: int


_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "private_key",
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    ),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("cn_id", re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")),
    ("phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
    ("email", re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")),
    (
        "generic_secret",
        re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key)\s*[:=]\s*\S{8,}"),
    ),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
)


def scan_text(text: str) -> tuple[DlpFinding, ...]:
    findings: list[DlpFinding] = []
    seen: set[tuple[str, int]] = set()
    for kind, pattern in _PATTERNS:
        for match in pattern.finditer(text):
            item = (kind, match.start())
            if item not in seen:
                seen.add(item)
                findings.append(DlpFinding(kind=kind, offset=match.start()))
    findings.sort(key=lambda item: (item.offset, item.kind))
    return tuple(findings)


def scan_bytes(body: bytes | str | None) -> tuple[DlpFinding, ...]:
    if body is None:
        return ()
    text = body.decode("utf-8", errors="ignore") if isinstance(body, bytes) else body
    return scan_text(text)


def redact(text: str) -> str:
    redacted = text
    for _kind, pattern in _PATTERNS:
        redacted = pattern.sub("[REDACTED]", redacted)
    return redacted