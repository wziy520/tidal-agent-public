"""Handler plugin contract shared by the runtime and all five handlers."""

from __future__ import annotations

import re
from enum import Enum
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator
from tidal.models import TaskType

SENSITIVE_KEY = re.compile(
    r"(?i)(^|_)(password|secret|api_?key|access_key|private_key|credential)($|_)"
    r"|^token$|_token$|^token_"
)
CREDENTIAL_REF = "credential_ref"


def _scan_sensitive(value: Any, path: str = "") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            key_name = str(key)
            if key_name != CREDENTIAL_REF and SENSITIVE_KEY.search(key_name):
                raise ValueError(f"params must not contain secrets: {path}{key_name}")
            _scan_sensitive(item, f"{path}{key_name}.")
    elif isinstance(value, (list, tuple)):
        for item in value:
            _scan_sensitive(item, path)


class HandlerStatus(str, Enum):  # noqa: UP042 - contract uses str Enum
    SUCCEEDED = "succeeded"
    FATAL = "fatal"
    RETRYABLE = "retryable"
    PREEMPTED = "preempted"
    TIMEOUT = "timeout"


class HandlerParams(BaseModel):
    """Boundary-validated params; unknown keys and secrets are rejected."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    @model_validator(mode="before")
    @classmethod
    def _reject_secrets(cls, value: Any) -> Any:
        _scan_sensitive(value)
        return value


class ArtifactRef(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    uri: str
    size: int = Field(ge=0)
    sha256: str


class HandlerResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: HandlerStatus
    summary: dict[str, Any] = Field(default_factory=dict)
    artifacts: tuple[ArtifactRef, ...] = ()
    tokens_used: int = 0
    cpu_seconds: float = 0.0
    error: str | None = None


class Handler(Protocol):
    task_type: TaskType
    params_model: type[HandlerParams]

    def validate_params(self, params: dict[str, Any]) -> HandlerParams: ...

    async def run(self, ctx: Any, params: HandlerParams) -> HandlerResult: ...