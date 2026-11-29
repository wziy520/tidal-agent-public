"""code_eval params (US-102/US-111/US-211/US-255)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from tidal_runtime.handlers.base import HandlerParams

MetricName = Literal["accuracy", "f1", "recall_at_k", "mrr", "p95_latency"]


class CodeEvalParams(HandlerParams):
    suite: Literal["static_gate", "model_eval", "flaky_triage", "contract_test"]
    snapshot_uri: str | None = None
    dataset_uri: str | None = None
    prompt_versions: list[str] = Field(default_factory=list, max_length=20)
    model_alias: str = "deepseek-v4.1-flash-1017"
    shard_size: int = Field(default=500, ge=1, le=5000)
    max_samples: int = Field(default=200_000, ge=1, le=1_000_000)
    endpoint_allowlist: tuple[str, ...] = ()
    metrics: list[MetricName] = Field(default_factory=lambda: ["accuracy"])
    severity_threshold: Literal["blocker", "critical", "major", "minor"] = "major"

    @model_validator(mode="after")
    def _check_aliases(self) -> CodeEvalParams:
        if self.model_alias.startswith(("http://", "https://")):
            raise ValueError("model_alias must be a gateway alias")
        for endpoint in self.endpoint_allowlist:
            if endpoint.startswith(("http://", "https://")):
                raise ValueError("endpoint_allowlist accepts aliases, not URLs")
        return self