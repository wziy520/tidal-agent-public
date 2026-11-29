"""doc params (US-122/US-201/US-209/US-233)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from tidal_runtime.handlers.base import HandlerParams


class SourceRef(HandlerParams):
    name: str = Field(min_length=1, max_length=200)
    uri: str = Field(min_length=1)
    media_type: Literal["md", "txt", "pdf", "docx", "xlsx", "json", "yaml"]
    classification: Literal["public", "internal", "confidential", "secret"] = "internal"


class DocParams(HandlerParams):
    template: Literal["prd", "api_docs", "table_docs", "runbook", "reply_draft"]
    sources: list[SourceRef] = Field(min_length=1, max_length=50)
    output_formats: list[Literal["md", "docx", "yaml"]] = Field(
        default_factory=lambda: ["md"]
    )
    sections: list[str] = Field(default_factory=list, max_length=50)
    language: Literal["zh", "en"] = "zh"
    max_chars_per_section: int = Field(default=8000, ge=500, le=50_000)
    glossary_uri: str | None = None