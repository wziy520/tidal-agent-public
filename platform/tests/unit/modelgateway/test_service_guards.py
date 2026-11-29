"""ChatService guard edges: audit failure, virtual-key rpm and client ownership."""

from __future__ import annotations

import httpx
import pytest

from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.errors import OpenAIError
from services.modelgateway.schemas import ChatCompletionRequest
from services.modelgateway.service import ChatService

from .conftest import (
    SECRET,
    FirstChoiceRng,
    RecordingMetrics,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

OK_BODY = {
    "id": "chatcmpl-guards",
    "object": "chat.completion",
    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
}


def _principal(**claims):
    return principal_from_token(
        make_token(**claims), key_provider=HmacKeyProvider(SECRET), audience="model-gateway"
    )


def _request() -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(
        {"model": "m1", "messages": [{"role": "user", "content": "hi"}]}
    )


def _service(*, settings=None, redis=None, audit=None):
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=OK_BODY)

    return ChatService(
        settings or service_settings(),
        endpoint_set(endpoint("ep-a", models=["m1"])),
        usage_repo=None,
        redis=redis,
        metrics=RecordingMetrics(),
        transport=httpx.MockTransport(handler),
        rng=FirstChoiceRng(),
        audit=audit,
    )


class BrokenAudit:
    async def append(self, entry):  # noqa: ANN001, ARG002
        raise RuntimeError("audit store down")


@pytest.mark.asyncio
async def test_aclose_only_closes_an_owned_client():
    service = _service()
    assert service._client.is_closed is False
    await service.aclose()
    assert service._client.is_closed is True


@pytest.mark.asyncio
async def test_audit_failure_does_not_mask_model_denial():
    service = _service(audit=BrokenAudit())
    principal = _principal(models=["other-model"], scopes=None)

    with pytest.raises(OpenAIError) as exc:
        await service.complete(principal, _request())

    assert exc.value.status == 403
    assert exc.value.code == "model_not_allowed"


@pytest.mark.asyncio
async def test_virtual_key_rpm_limit_returns_key_rate_limited(redis):
    service = _service(
        settings=service_settings(mock=True),
        redis=redis,
    )
    principal = _principal(key_id="key-1", models=["m1"], rpm=1, scopes=None)

    first = await service.complete(principal, _request())
    assert first.status == 200

    with pytest.raises(OpenAIError) as exc:
        await service.complete(principal, _request())
    assert exc.value.status == 429
    assert exc.value.code == "key_rate_limited"
    assert exc.value.retry_after is not None