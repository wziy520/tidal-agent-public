"""review params (US-104/US-131/US-209/US-234)."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from tidal_runtime.handlers.base import HandlerParams


class InputRef(HandlerParams):
    kind: Literal["diff", "sast", "logs", "sql", "docs", "alert", "openapi"]
    uri: str | None = None
    mcp_tool: str | None = None
    redact: bool = True

    @model_validator(mode="after")
    def _exactly_one_source(self) -> InputRef:
        if (self.uri is None) == (self.mcp_tool is None):
            raise ValueError("uri 与 mcp_tool 必须二选一")
        if self.uri is not None and self.uri.startswith(("http://", "https://")):
            raise ValueError("review 只读取对象存储或 MCP 只读工具，禁止公网 URL")
        return self


class ReviewParams(HandlerParams):
    target: Literal["incident", "sast", "sql", "docs", "contract", "permission"]
    inputs: list[InputRef] = Field(min_length=1, max_length=50)
    time_window: tuple[datetime, datetime] | None = None
    max_candidates: int = Field(default=10, ge=1, le=50)
    severity_rules: str = "default"
    include_evidence: bool = True