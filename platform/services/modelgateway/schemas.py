"""Boundary schemas for the OpenAI-compatible model gateway.

All external input is validated here with ``extra="forbid"`` for configuration
and ``extra="allow"`` for chat payloads (OpenAI SDK forward compatibility).
Frozen models are never mutated; copies are returned on update.
"""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ENDPOINT_NAME_PATTERN = r"^[a-z0-9][a-z0-9.\-]{1,63}$"
MOCK_BEHAVIORS = ("ok", "fail_5xx", "timeout", "rate_limit", "stream_abort")
STRIPPED_REQUEST_FIELDS = frozenset({"api_key", "tenant", "user"})
# A request may name a logical model only.  Deployment/upstream selection is
# gateway-owned; accepting these fields re-opens the LiteLLM #24770 bypass.
FORBIDDEN_REQUEST_FIELDS = frozenset({"deployment", "upstream", "api_base"})
MAX_REQUEST_BYTES = 1024 * 1024

MockBehavior = Literal["ok", "fail_5xx", "timeout", "rate_limit", "stream_abort"]


class EndpointConfig(BaseModel):
    """One upstream OpenAI-compatible endpoint.

    ``api_key_env`` stores the *name* of the environment variable only; the
    secret value is read at request time and never persisted in this model.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(pattern=ENDPOINT_NAME_PATTERN)
    base_url: str
    api_key_env: str | None = None
    models: tuple[str, ...] = Field(min_length=1)
    weight: float = Field(default=1.0, gt=0)
    timeout_s: float = Field(default=120.0, gt=0, le=600)
    stream_idle_timeout_s: float = Field(default=60.0, gt=0)
    max_attempts: int = Field(default=1, ge=0, le=2)
    # Whether this upstream honours ``stream_options.include_usage``.  The
    # gateway cannot change response headers once bytes flow, so unless the
    # operator explicitly declares support it reports ``estimated: true`` up
    # front instead of claiming exact accounting it may not deliver.
    stream_usage_supported: bool = False
    headers: dict[str, str] = Field(default_factory=dict)
    mock_behavior: MockBehavior = "ok"

    # Runtime state (not configuration): missing keys disable an endpoint.
    enabled: bool = True
    mock: bool = False

    @field_validator("base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        parts = urlsplit(value)
        if parts.scheme not in {"http", "https", "mock"}:
            raise ValueError("base_url must use http, https or mock scheme")
        if parts.username is not None or parts.password is not None:
            raise ValueError("base_url must not contain userinfo")
        if parts.query or parts.fragment:
            raise ValueError("base_url must not contain query or fragment")
        if parts.scheme != "mock" and not parts.hostname:
            raise ValueError("base_url must contain a host")
        return value.rstrip("/")

    @field_validator("api_key_env")
    @classmethod
    def _validate_api_key_env(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("api_key_env must be non-empty when provided")
        return value

    @field_validator("models")
    @classmethod
    def _validate_models(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not model.strip() for model in value):
            raise ValueError("model names must be non-empty")
        if len(set(value)) != len(value):
            raise ValueError("duplicate model in endpoint models list")
        return value

    @model_validator(mode="before")
    @classmethod
    def _derive_mock(cls, data: Any) -> Any:
        if isinstance(data, dict) and str(data.get("base_url", "")).startswith("mock://"):
            return {**data, "mock": True}
        return data


class EndpointSet(BaseModel):
    """Immutable resolved endpoint configuration."""

    model_config = ConfigDict(frozen=True)

    endpoints: tuple[EndpointConfig, ...] = ()
    model_aliases: dict[str, str] = Field(default_factory=dict)
    missing_api_key_envs: tuple[str, ...] = ()

    def enabled_endpoints(self) -> tuple[EndpointConfig, ...]:
        return tuple(endpoint for endpoint in self.endpoints if endpoint.enabled)

    def endpoint_by_name(self, name: str) -> EndpointConfig | None:
        for endpoint in self.endpoints:
            if endpoint.name == name:
                return endpoint
        return None

    @property
    def is_mock(self) -> bool:
        return bool(self.endpoints) and all(endpoint.mock for endpoint in self.endpoints)


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="allow")

    role: str = Field(min_length=1)
    content: str | list[dict[str, Any]]


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="allow")

    model: str = Field(min_length=1)
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False

    @model_validator(mode="before")
    @classmethod
    def _reject_deployment_overrides(cls, data: Any) -> Any:
        if isinstance(data, dict):
            forbidden = FORBIDDEN_REQUEST_FIELDS.intersection(data)
            if forbidden:
                fields = ", ".join(sorted(forbidden))
                raise ValueError(f"request must not set {fields}")
        return data

    def to_upstream_payload(self) -> dict[str, Any]:
        """Return a new payload without sandbox-controlled identity fields."""

        payload = self.model_dump(mode="python")
        for key in STRIPPED_REQUEST_FIELDS:
            payload.pop(key, None)
        return payload