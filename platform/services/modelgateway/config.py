"""Model-gateway settings (``TIDAL_MGW_*``) and endpoint loading.

Configuration is fail-fast: invalid endpoint documents abort startup, while an
endpoint whose declared secret variable is empty is merely marked disabled so
the remaining endpoints can still serve traffic.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from services.modelgateway.schemas import EndpointConfig, EndpointSet
from tidal.errors import ValidationError

DEFAULT_ENDPOINT_NAME = "deepseek-v4.1-flash-1017"


class ModelGatewaySettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TIDAL_MGW_",
        frozen=True,
        extra="ignore",
        case_sensitive=False,
    )

    endpoints: str = ""
    config_file: str = ""
    default_endpoint: str = DEFAULT_ENDPOINT_NAME
    mock: bool = False
    mock_latency_ms: int = Field(default=0, ge=0)
    allow_http: bool = False
    connect_timeout_s: float = Field(default=5.0, gt=0)
    total_timeout_s: float = Field(default=120.0, gt=0, le=600)
    stream_idle_timeout_s: float = Field(default=60.0, gt=0, le=600)
    max_attempts: int = Field(default=2, ge=1, le=3)
    retry_backoff_ms: int = Field(default=100, ge=0)
    breaker_failures: int = Field(default=5, ge=1)
    breaker_open_s: float = Field(default=30.0, gt=0)
    ratelimit_rps: float = Field(default=5.0, gt=0)
    ratelimit_burst: int = Field(default=10, ge=1)
    ratelimit_fail_open: bool = True
    daily_token_quota: int = Field(default=20_000_000, ge=1)
    budget_fail_mode: Literal["closed", "open"] = "closed"
    degrade_to_usage_repo: bool = False
    model_token_budgets: dict[str, int] = Field(default_factory=dict)
    budget_breaker_failures: int = Field(default=3, ge=1)
    budget_breaker_open_s: float = Field(default=30.0, gt=0)
    task_key_ttl_s: int = Field(default=86_400, ge=1)
    jwt_aud: str = "model-gateway"
    jwt_alg: str = "HS256"
    oidc_jwks_url: str = ""
    dev_auth_secret: str = Field(default="", repr=False)
    log_prompts: bool = False
    chars_per_token: int = Field(default=4, ge=1)
    per_endpoint_concurrency: int = Field(default=64, ge=1)
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)
    # Airgap mode: enforce endpoint allowlist, offline env and negative DNS at
    # process startup.  Off by default so dev/test apps can start anywhere.
    sovereignty_startup_check: bool = False


def _default_endpoints() -> tuple[EndpointConfig, ...]:
    return (
        EndpointConfig(
            name=DEFAULT_ENDPOINT_NAME,
            base_url=f"mock://{DEFAULT_ENDPOINT_NAME}",
            models=(DEFAULT_ENDPOINT_NAME,),
            weight=1.0,
        ),
    )


def _read_document(settings: ModelGatewaySettings) -> list[dict[str, Any]] | dict[str, Any] | None:
    if settings.endpoints.strip():
        try:
            return json.loads(settings.endpoints)
        except json.JSONDecodeError as exc:
            raise ValidationError(f"TIDAL_MGW_ENDPOINTS is not valid JSON: {exc}") from exc
    if not settings.config_file.strip():
        return None
    path = Path(settings.config_file)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValidationError(f"cannot read endpoint config file: {exc}") from exc
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml  # optional: only needed for YAML config files
        except ImportError as exc:  # pragma: no cover - dependency guard
            raise ValidationError("YAML config requires PyYAML to be installed") from exc
        try:
            return yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise ValidationError(f"invalid YAML endpoint config: {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValidationError(f"invalid JSON endpoint config: {exc}") from exc


def _split_document(
    document: list[dict[str, Any]] | dict[str, Any] | None,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    if document is None:
        return [], {}
    if isinstance(document, list):
        return document, {}
    if not isinstance(document, dict) or "endpoints" not in document:
        raise ValidationError("endpoint document must be a list or contain 'endpoints'")
    endpoints = document.get("endpoints")
    aliases = document.get("model_aliases") or {}
    if not isinstance(endpoints, list) or not isinstance(aliases, dict):
        raise ValidationError("'endpoints' must be a list and 'model_aliases' a mapping")
    return endpoints, {str(k): str(v) for k, v in aliases.items()}


def _validate_http_scheme(endpoint: EndpointConfig, allow_http: bool) -> None:
    if endpoint.base_url.startswith("http://") and not allow_http:
        raise ValidationError(
            f"endpoint {endpoint.name!r} uses http; set TIDAL_MGW_ALLOW_HTTP=true "
            "only for cluster-internal inference"
        )


def _check_uniqueness(endpoints: list[EndpointConfig]) -> None:
    names = [endpoint.name for endpoint in endpoints]
    if len(set(names)) != len(names):
        raise ValidationError("endpoint names must be unique")


def _apply_runtime_state(
    endpoints: list[EndpointConfig],
    settings: ModelGatewaySettings,
    environ: Mapping[str, str],
) -> tuple[list[EndpointConfig], tuple[str, ...]]:
    resolved: list[EndpointConfig] = []
    missing: list[str] = []
    for endpoint in endpoints:
        if settings.mock:
            endpoint = endpoint.model_copy(update={"mock": True})
        if endpoint.mock:
            resolved.append(endpoint.model_copy(update={"enabled": True}))
            continue
        if endpoint.api_key_env is None:
            resolved.append(endpoint)
            continue
        if environ.get(endpoint.api_key_env, "").strip():
            resolved.append(endpoint)
            continue
        missing.append(endpoint.api_key_env)
        resolved.append(endpoint.model_copy(update={"enabled": False}))
    return resolved, tuple(sorted(set(missing)))


def load_endpoint_set(
    settings: ModelGatewaySettings | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> EndpointSet:
    """Parse, validate and enrich endpoint configuration. Single entry point."""

    settings = settings or ModelGatewaySettings()
    environ = os.environ if environ is None else environ
    raw_endpoints, aliases = _split_document(_read_document(settings))

    if not raw_endpoints:
        endpoints = list(_default_endpoints())
    else:
        try:
            endpoints = [EndpointConfig.model_validate(item) for item in raw_endpoints]
        except ValueError as exc:
            raise ValidationError(f"invalid endpoint configuration: {exc}") from exc

    _check_uniqueness(endpoints)
    for endpoint in endpoints:
        _validate_http_scheme(endpoint, settings.allow_http)

    resolved, missing = _apply_runtime_state(endpoints, settings, environ)
    return EndpointSet(
        endpoints=tuple(resolved),
        model_aliases=aliases,
        missing_api_key_envs=missing,
    )