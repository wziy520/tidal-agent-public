"""PolicyClient: modes, cache TTL, revocation, fail-closed, explain, metrics."""

from __future__ import annotations

from datetime import timedelta

import pytest

from services.policy.bundle import BundleStore
from services.policy.client import PolicyClient, build_client
from services.policy.metrics import PolicyMetrics
from tests.unit.policy.conftest import (
    NOW,
    FakeVerifier,
    make_bundle,
    make_request,
)
from tidal.authz import Decision, Operations, PolicyUnavailableError
from tidal.config import TidalSettings
from tidal.org import DataLevel


class FakeClock:
    def __init__(self, now=NOW) -> None:
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds: float):
        self.now = self.now + timedelta(seconds=seconds)
        return self.now


class FakeEngine:
    def __init__(self, decision: Decision | None = None, error: Exception | None = None):
        self.calls = 0
        self.decision = decision
        self.error = error

    async def decide(self, req):
        self.calls += 1
        if self.error is not None:
            raise self.error
        return self.decision or Decision(
            allowed=True, policy_version="v1", policy_id="default.allow"
        )


def _deny(reason: str = "project_not_granted") -> Decision:
    return Decision(
        allowed=False,
        policy_version="v1",
        policy_id="abac.project_scope",
        reason=reason,
    )


def _client(engine, **overrides) -> PolicyClient:
    clock = overrides.pop("clock", FakeClock())
    metrics = overrides.pop("metrics", None)
    store = overrides.pop("bundle_store", None)
    return PolicyClient(engine, clock=clock, metrics=metrics, bundle_store=store, **overrides)


@pytest.mark.asyncio
async def test_enforce__returns_engine_decision_and_caches():
    engine = FakeEngine()
    client = _client(engine, mode="enforce", cache_ttl_s=30)
    first = await client.decide(make_request(Operations.TASK_SUBMIT))
    assert first.allowed
    again = make_request(Operations.TASK_SUBMIT)
    second = await client.decide(
        again.model_copy(
            update={
                "request_id": "req-2",
                "context": again.context.model_copy(
                    update={"request_ts": NOW + timedelta(seconds=1)}
                ),
            }
        )
    )
    assert second.allowed
    assert engine.calls == 1
    assert len(client.decision_log.records) == 2


@pytest.mark.asyncio
async def test_cache__expires_after_ttl_and_can_be_invalidated():
    engine = FakeEngine()
    clock = FakeClock()
    client = _client(engine, mode="enforce", cache_ttl_s=30, clock=clock)
    await client.decide(make_request(Operations.TASK_SUBMIT))
    clock.advance(31)
    await client.decide(make_request(Operations.TASK_SUBMIT))
    assert engine.calls == 2
    clock.advance(1)
    removed = await client.invalidate_subject("u-1")
    assert removed == 1
    await client.decide(make_request(Operations.TASK_SUBMIT))
    assert engine.calls == 3
    client.invalidate_all()
    await client.decide(make_request(Operations.TASK_SUBMIT))
    assert engine.calls == 4


@pytest.mark.asyncio
async def test_cache__ttl_zero_disables_cache():
    engine = FakeEngine()
    client = _client(engine, mode="enforce", cache_ttl_s=0)
    await client.decide(make_request(Operations.TASK_SUBMIT))
    await client.decide(make_request(Operations.TASK_SUBMIT))
    assert engine.calls == 2


@pytest.mark.asyncio
async def test_shadow__allows_but_records_would_deny():
    engine = FakeEngine(_deny())
    metrics = PolicyMetrics()
    client = _client(engine, mode="shadow", metrics=metrics)
    decision = await client.decide(make_request(Operations.TASK_SUBMIT))
    assert decision.allowed
    assert decision.reason == "shadow:project_not_granted"
    record = client.decision_log.records[-1]
    assert record.result == "would_deny"
    assert record.hard_deny is False
    assert (
        metrics.registry.get_sample_value(
            "policy_decisions_total",
            {"pep": "pep-1", "result": "would_deny", "hard_deny": "false"},
        )
        == 1.0
    )


@pytest.mark.asyncio
async def test_off_mode__allows_without_engine():
    engine = FakeEngine(_deny())
    client = _client(engine, mode="off")
    decision = await client.decide(make_request(Operations.TASK_SUBMIT))
    assert decision.allowed
    assert decision.policy_id == "policy.off"
    assert engine.calls == 0


@pytest.mark.asyncio
async def test_fail_closed__engine_exception_denies_and_is_not_cached():
    engine = FakeEngine(error=RuntimeError("opa down"))
    client = _client(engine, mode="enforce", cache_ttl_s=30)
    decision = await client.decide(make_request(Operations.TASK_SUBMIT))
    assert not decision.allowed
    assert decision.reason == "policy_unavailable"
    assert decision.policy_id == "fail.closed"
    await client.decide(make_request(Operations.TASK_SUBMIT))
    assert engine.calls == 2


@pytest.mark.asyncio
async def test_fail_closed__also_applies_in_shadow():
    engine = FakeEngine(error=RuntimeError("timeout"))
    client = _client(engine, mode="shadow")
    decision = await client.decide(make_request(Operations.TASK_SUBMIT))
    assert not decision.allowed
    assert decision.reason == "policy_unavailable"


@pytest.mark.asyncio
async def test_explain__does_not_leak_sensitive_subject_attributes(subject):
    engine = FakeEngine(_deny("clearance_insufficient"))
    client = _client(engine, mode="enforce")
    explanation = await client.explain(
        make_request(
            Operations.TASK_SUBMIT,
            subject=subject,
            resource={"data_level": DataLevel.L4},
        )
    )
    payload = explanation.model_dump_json()
    assert explanation.allowed is False
    assert explanation.missing_attributes == ("clearance",)
    assert "CN" not in payload
    assert "ECCN-1" not in payload
    assert "nationality" not in payload


@pytest.mark.asyncio
async def test_explain__shadow_and_off():
    shadow_engine = FakeEngine(_deny())
    shadow = _client(shadow_engine, mode="shadow")
    explained = await shadow.explain(make_request(Operations.TASK_SUBMIT))
    assert explained.allowed is True
    assert explained.shadow is True
    off = _client(FakeEngine(_deny()), mode="off")
    explained_off = await off.explain(make_request(Operations.TASK_SUBMIT))
    assert explained_off.allowed is True
    assert explained_off.policy_id == "policy.off"


@pytest.mark.asyncio
async def test_explain__unavailable_raises():
    client = _client(FakeEngine(error=RuntimeError("x")), mode="enforce")
    with pytest.raises(PolicyUnavailableError):
        await client.explain(make_request(Operations.TASK_SUBMIT))


def test_constructor__rejects_invalid_mode():
    with pytest.raises(ValueError):
        PolicyClient(FakeEngine(), mode="audit")
    with pytest.raises(ValueError):
        PolicyClient(FakeEngine(), fail_mode="open")
    with pytest.raises(ValueError):
        PolicyClient(FakeEngine(), cache_ttl_s=-1)


@pytest.mark.asyncio
async def test_metrics_bundle_age_and_decision_log_hash():
    store = BundleStore()
    store.install(make_bundle(), now=NOW, verifier=FakeVerifier())
    metrics = PolicyMetrics()
    client = _client(
        FakeEngine(), mode="enforce", metrics=metrics, bundle_store=store
    )
    await client.decide(make_request(Operations.TASK_SUBMIT))
    assert (
        metrics.registry.get_sample_value("policy_bundle_age_seconds") == 300.0
    )
    record = client.decision_log.records[-1]
    assert len(record.input_hash) == 64
    payload = record.model_dump_json()
    assert "CN-SH" not in payload
    assert "ECCN-1" not in payload
    assert record.policy_version == "v1"


@pytest.mark.asyncio
async def test_build_client__uses_settings():
    settings = TidalSettings(
        policy_mode="enforce", policy_cache_ttl_s=5, policy_fail_mode="closed"
    )
    client = build_client(settings, engine=FakeEngine())
    assert client.mode == "enforce"
    decision = await client.decide(make_request(Operations.TASK_SUBMIT))
    assert decision.allowed