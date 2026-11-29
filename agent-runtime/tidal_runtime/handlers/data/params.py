"""data params (US-112/US-121/US-233/US-246)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.base import HandlerParams
from tidal_runtime.handlers.data.sql_guard import assert_read_only


class DedupSpec(HandlerParams):
    exact: bool = True
    near: bool = False
    simhash_bits: int = Field(default=64, ge=32, le=128)
    threshold: float = Field(default=0.9, ge=0.0, le=1.0)


class ClassifySpec(HandlerParams):
    """Ticket/row classification options (US-233)."""

    labels: list[str] = Field(default_factory=list, max_length=50)
    text_fields: list[str] = Field(default_factory=list, max_length=50)


class ExtractSpec(HandlerParams):
    """Deterministic entity extraction options (US-233/US-246)."""

    fields: list[Literal["email", "phone", "amount", "date", "id"]] = Field(
        default_factory=list, max_length=5
    )
    text_fields: list[str] = Field(default_factory=list, max_length=50)


class DataParams(HandlerParams):
    operations: list[
        Literal[
            "dedup",
            "pii_mask",
            "quality_rules",
            "sql_review",
            "aggregate",
            "classify",
            "extract",
        ]
    ] = Field(default_factory=list)
    input_uri: str = Field(min_length=1)
    output_format: Literal["jsonl", "csv", "xlsx"] = "jsonl"
    shard_rows: int = Field(default=50_000, ge=1_000, le=500_000)
    row_limit: int = Field(default=5_000_000, ge=1, le=20_000_000)
    dedup: DedupSpec | None = None
    classify: ClassifySpec | None = None
    extract: ExtractSpec | None = None
    sql: str | None = None
    dataset: str | None = None
    row_limit_result: int = Field(default=10_000, ge=1, le=100_000)

    @model_validator(mode="after")
    def _validate_sql(self) -> DataParams:
        if self.sql:
            try:
                assert_read_only(self.sql)
            except FatalError as exc:
                raise ValueError(str(exc)) from exc
        if self.input_uri.startswith(("http://", "https://")):
            raise ValueError("input_uri must be an object-storage URI")
        return self