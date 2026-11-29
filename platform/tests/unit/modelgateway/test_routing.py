"""MGW-T05: model resolution and weighted routing (RED first)."""

from __future__ import annotations

import random

import pytest
from pydantic import ValidationError as PydanticValidationError

from services.modelgateway.routing import (
    healthy_candidates,
    ordered_candidates,
    pick_endpoint,
    resolve_model,
)
from services.modelgateway.schemas import EndpointConfig, EndpointSet


def _endpoint(name: str, models, weight: float = 1.0, enabled: bool = True) -> EndpointConfig:
    return EndpointConfig(
        name=name,
        base_url=f"https://{name}.example.com/v1",
        models=tuple(models),
        weight=weight,
        enabled=enabled,
    )


def _endpoint_set(*endpoints: EndpointConfig, aliases=None) -> EndpointSet:
    return EndpointSet(endpoints=tuple(endpoints), model_aliases=aliases or {})


def test_resolve_by_model_lists_all_providers():
    ep_a = _endpoint("ep-a", ["m1"])
    ep_b = _endpoint("ep-b", ["m1"])
    resolved = resolve_model("m1", _endpoint_set(ep_a, ep_b))
    assert resolved is not None
    model, candidates = resolved
    assert model == "m1"
    assert [e.name for e in candidates] == ["ep-a", "ep-b"]


def test_resolve_by_endpoint_name_uses_declared_model():
    endpoint = _endpoint("friendly-name", ["actual-model"])
    model, candidates = resolve_model("friendly-name", _endpoint_set(endpoint))
    assert model == "actual-model"
    assert candidates[0].name == "friendly-name"


def test_resolve_alias_one_hop():
    endpoint = _endpoint("ep-a", ["m1"])
    resolved = resolve_model(
        "default", _endpoint_set(endpoint, aliases={"default": "m1"})
    )
    assert resolved == ("m1", (endpoint,))


def test_unknown_model_returns_none_no_default_fallback():
    endpoint = _endpoint("ep-a", ["m1"])
    assert resolve_model("does-not-exist", _endpoint_set(endpoint)) is None


def test_disabled_endpoint_never_candidate():
    active = _endpoint("ep-a", ["m1"])
    disabled = _endpoint("ep-b", ["m1"], enabled=False)
    model, candidates = resolve_model("m1", _endpoint_set(active, disabled))
    assert [e.name for e in candidates] == ["ep-a"]


def test_weights_produce_two_to_one_ratio():
    ep_a = _endpoint("ep-a", ["m1"], weight=100)
    ep_b = _endpoint("ep-b", ["m1"], weight=50)
    rng = random.Random(1234)
    counts = {"ep-a": 0, "ep-b": 0}
    for _ in range(1000):
        chosen = pick_endpoint((ep_a, ep_b), rng)
        assert chosen is not None
        counts[chosen.name] += 1
    ratio = counts["ep-a"] / counts["ep-b"]
    assert 1.85 <= ratio <= 2.15
    share = counts["ep-a"] / 1000
    assert abs(share - 2 / 3) <= 0.03


def test_pick_with_no_candidates_returns_none():
    assert pick_endpoint((), random.Random(1)) is None


def test_ordered_candidates_contains_each_once():
    eps = tuple(_endpoint(f"ep-{i}", ["m1"], weight=float(i + 1)) for i in range(5))
    ordered = ordered_candidates(eps, random.Random(7))
    assert sorted(e.name for e in ordered) == sorted(e.name for e in eps)


def test_healthy_candidates_filters_open_breakers():
    ep_a = _endpoint("ep-a", ["m1"])
    ep_b = _endpoint("ep-b", ["m1"])
    healthy = healthy_candidates((ep_a, ep_b), lambda name: name == "ep-b")
    assert [e.name for e in healthy] == ["ep-b"]


def test_candidate_weights_must_be_positive():
    with pytest.raises(PydanticValidationError):
        _endpoint("ep-a", ["m1"], weight=0)