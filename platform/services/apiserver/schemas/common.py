"""Shared response-envelope schemas."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class PageMeta(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int = Field(ge=0)
    page: int = Field(ge=1)
    limit: int = Field(ge=1)


class ErrorBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    details: list[dict[str, Any]] | None = None


class Envelope(BaseModel):
    """Documentation model for the uniform response envelope."""

    model_config = ConfigDict(extra="forbid")

    success: bool
    data: Any | None = None
    error: ErrorBody | None = None
    meta: PageMeta | None = None