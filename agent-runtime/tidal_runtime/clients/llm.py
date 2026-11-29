"""OpenAI-compatible client pointed exclusively at the model gateway."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from typing import Any, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field

from tidal_runtime.errors import FatalError, RetryableError

RETRYABLE_STATUS = frozenset({429, 500, 502, 503, 504})


class LLMUsage(BaseModel):
    model_config = ConfigDict(frozen=True)

    prompt_tokens: int = Field(default=0, ge=0)
    completion_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)


class LLMResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    content: str
    usage: LLMUsage = Field(default_factory=LLMUsage)
    model: str = ""


class LLMClientLike(Protocol):
    async def chat(
        self,
        messages: Sequence[dict[str, str]],
        model: str,
        **kwargs: Any,
    ) -> LLMResponse: ...


class LLMClient:
    def __init__(
        self,
        base_url: str,
        token_provider: Callable[[], str | None],
        *,
        allowed_models: tuple[str, ...] = (),
        client: httpx.AsyncClient | None = None,
        timeout: tuple[float, float] = (10.0, 300.0),
        max_retries: int = 2,
        sleep: Callable[[float], Any] = asyncio.sleep,
        on_usage: Callable[[LLMUsage], None] | None = None,
    ) -> None:
        if not base_url.startswith(("http://", "https://")):
            raise FatalError("invalid_model_gateway_url")
        self._base_url = base_url.rstrip("/")
        self._token_provider = token_provider
        self._allowed_models = frozenset(allowed_models)
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(
            timeout[0], read=timeout[1]
        ))
        self._max_retries = max_retries
        self._sleep = sleep
        self._on_usage = on_usage

    def _validate_model(self, model: str) -> None:
        if not model or model.startswith(("http://", "https://")):
            raise FatalError("model_alias_must_be_gateway_alias")
        if self._allowed_models and model not in self._allowed_models:
            raise FatalError(f"model_alias_not_allowed: {model}")

    def _headers(self) -> dict[str, str]:
        token = self._token_provider()
        return {"Authorization": f"Bearer {token}"} if token else {}

    async def chat(
        self,
        messages: Sequence[dict[str, str]],
        model: str,
        *,
        temperature: float = 0.0,
        max_tokens: int | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        self._validate_model(model)
        body: dict[str, Any] = {
            "model": model,
            "messages": list(messages),
            "temperature": temperature,
        }
        if max_tokens is not None:
            body["max_tokens"] = max_tokens
        if response_format is not None:
            body["response_format"] = response_format
        url = f"{self._base_url}/v1/chat/completions"
        last_error: Exception | None = None
        for attempt in range(self._max_retries + 1):
            try:
                response = await self._client.post(
                    url, json=body, headers=self._headers()
                )
            except httpx.HTTPError as exc:
                last_error = exc
                if attempt < self._max_retries:
                    await self._sleep(0.2 * (2**attempt))
                    continue
                raise RetryableError(f"llm_transport: {exc}") from exc
            if response.status_code in RETRYABLE_STATUS and attempt < self._max_retries:
                await self._sleep(0.2 * (2**attempt))
                continue
            if response.status_code in RETRYABLE_STATUS:
                raise RetryableError(f"llm_status_{response.status_code}")
            if response.status_code >= 300:
                raise FatalError(f"llm_status_{response.status_code}")
            return self._parse(response.json(), model)
        raise RetryableError(str(last_error or "llm_failed"))

    def _parse(self, payload: dict[str, Any], model: str) -> LLMResponse:
        try:
            content = payload["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise RetryableError("llm_malformed_response") from exc
        usage_payload = payload.get("usage") or {}
        usage = LLMUsage(
            prompt_tokens=int(usage_payload.get("prompt_tokens", 0)),
            completion_tokens=int(usage_payload.get("completion_tokens", 0)),
            total_tokens=int(usage_payload.get("total_tokens", 0)),
        )
        if self._on_usage is not None:
            self._on_usage(usage)
        return LLMResponse(
            content=str(content or ""),
            usage=usage,
            model=str(payload.get("model", model)),
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()