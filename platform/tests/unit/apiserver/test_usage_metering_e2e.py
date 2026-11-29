"""Metering -> UsageRepo -> showback/settlement, end to end (tokens_out fix)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest

from services.apiserver.repository.memory import memory_bundle
from services.apiserver.repository.settlements import (
    MemorySettlementRepo,
    SettlementPricing,
)
from services.apiserver.services.usage_service import UsageService
from services.modelgateway.auth import HmacKeyProvider, principal_from_token
from services.modelgateway.schemas import ChatCompletionRequest
from services.modelgateway.service import ChatService
from tests.unit.apiserver.conftest import make_settings, seed_tenant
from tests.unit.modelgateway.conftest import (
    SECRET,
    FirstChoiceRng,
    endpoint,
    endpoint_set,
    make_token,
    service_settings,
)

NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
UPSTREAM_BODY = {
    "id": "chatcmpl-e2e",
    "object": "chat.completion",
    "created": 1_700_000_000,
    "model": "m1",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "done"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500},
}


def _principal():
    return principal_from_token(
        make_token(task="task-e2e"),
        key_provider=HmacKeyProvider(SECRET),
        audience="model-gateway",
    )


def _request() -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate(
        {"model": "m1", "messages": [{"role": "user", "content": "hello"}]}
    )


@pytest.mark.asyncio
async def test_gateway_usage_reaches_showback_and_settlement_with_output_tokens():
    clock = lambda: NOW  # noqa: E731 - deterministic day boundary
    bundle = memory_bundle(clock=clock)
    await seed_tenant(bundle, "tenant-1", "u-1")

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=UPSTREAM_BODY)

    client = httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=httpx.Timeout(2.0),
        trust_env=False,
        follow_redirects=False,
    )
    gateway = ChatService(
        service_settings(),
        endpoint_set(endpoint("ep-a", models=["m1"])),
        usage_repo=bundle.usage,
        redis=None,
        http_client=client,
        rng=FirstChoiceRng(),
        clock=clock,
    )
    try:
        outcome = await gateway.complete(_principal(), _request())
    finally:
        await client.aclose()
    assert outcome.status == 200

    settings = make_settings(
        cost_cpu_hour=2.0,
        cost_per_1k_tokens=0.5,
        cost_per_1k_completion_tokens=1.5,
    )
    usage = UsageService(bundle, settings)
    rows, total = await usage.daily_rows(
        tenant_id="tenant-1",
        start=NOW.date(),
        end=NOW.date(),
        page=1,
        limit=10,
    )
    assert total == 1
    row = rows[0]
    assert (row.tokens_in, row.tokens_out) == (1000, 500)
    assert row.task_count == 0  # no platform task rows; usage is still billed
    # 1000/1000*0.5 + 500/1000*1.5 = 0.5 + 0.75
    assert row.cost_estimate == 1.25

    pricing = SettlementPricing(
        cpu_hour=Decimal("2.00"),
        per_1k_tokens=Decimal("0.50"),
        per_1k_completion_tokens=Decimal("1.50"),
        currency="CNY",
    )
    settlements = MemorySettlementRepo(
        bundle.usage, bundle.tasks, clock=bundle.clock, pricing=pricing
    )
    record = await settlements.generate("tenant-1", "2026-11")
    assert record.tokens == 1500
    assert record.cpu_hours == 0.0
    assert record.amount == Decimal("1.25")
    assert record.currency == "CNY"


@pytest.mark.asyncio
async def test_usage_totals_fall_back_to_input_for_legacy_total_only_rows():
    bundle = memory_bundle(clock=lambda: NOW)
    await seed_tenant(bundle, "tenant-1", "u-1")
    from tidal.models import UsageRecord

    await bundle.usage.record(
        UsageRecord(
            tenant_id="tenant-1",
            task_id="legacy",
            ts=NOW,
            tokens=42,
        )
    )
    totals = await bundle.usage.daily_totals("tenant-1", NOW.date())
    assert totals.tokens == 42
    assert totals.tokens_in == 42
    assert totals.tokens_out == 0