"""Model resolution, weighted endpoint selection and model listing.

Routing is pure: randomness is injected so weighted selection can be tested
with a fixed seed.  Weights only decide preference; failover order is built by
drawing weighted choices without replacement.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable, Sequence

from services.modelgateway.schemas import EndpointConfig, EndpointSet

MODEL_CREATED_TS = 1_763_740_800


def resolve_model(
    model: str,
    endpoint_set: EndpointSet,
) -> tuple[str, tuple[EndpointConfig, ...]] | None:
    """Resolve a request model to ``(canonical_model, candidates)``.

    Order: exact endpoint name -> endpoint ``models`` list -> alias (one hop).
    Returns ``None`` when nothing matches; the gateway never silently falls
    back to the default model.
    """

    resolved = _resolve_once(model, endpoint_set)
    if resolved is None and model in endpoint_set.model_aliases:
        resolved = _resolve_once(endpoint_set.model_aliases[model], endpoint_set)
    return resolved


def _resolve_once(
    model: str, endpoint_set: EndpointSet
) -> tuple[str, tuple[EndpointConfig, ...]] | None:
    enabled = endpoint_set.enabled_endpoints()
    direct = tuple(endpoint for endpoint in enabled if model in endpoint.models)
    if direct:
        return model, direct
    by_name = tuple(endpoint for endpoint in enabled if endpoint.name == model)
    if by_name:
        canonical = by_name[0].models[0]
        candidates = tuple(endpoint for endpoint in enabled if canonical in endpoint.models)
        return canonical, candidates
    return None


def pick_endpoint(
    candidates: Sequence[EndpointConfig],
    rng: random.Random | None = None,
) -> EndpointConfig | None:
    """Weighted random choice over healthy candidates."""

    if not candidates:
        return None
    rng = rng or random.Random()
    total = sum(endpoint.weight for endpoint in candidates)
    draw = rng.uniform(0.0, total)
    cumulative = 0.0
    for endpoint in candidates:
        cumulative += endpoint.weight
        if draw < cumulative:
            return endpoint
    return candidates[-1]


def ordered_candidates(
    candidates: Iterable[EndpointConfig],
    rng: random.Random | None = None,
) -> tuple[EndpointConfig, ...]:
    """Weighted preference order used for failover (no replacement)."""

    remaining = list(candidates)
    rng = rng or random.Random()
    ordered: list[EndpointConfig] = []
    while remaining:
        chosen = pick_endpoint(remaining, rng)
        if chosen is None:  # pragma: no cover - defensive
            break
        ordered.append(chosen)
        remaining = [endpoint for endpoint in remaining if endpoint.name != chosen.name]
    return tuple(ordered)


def healthy_candidates(
    candidates: Sequence[EndpointConfig],
    allow: Callable[[str], bool],
) -> tuple[EndpointConfig, ...]:
    """Drop candidates whose breaker currently rejects traffic."""

    return tuple(endpoint for endpoint in candidates if allow(endpoint.name))


def is_alias(model: str, endpoint_set: EndpointSet) -> bool:
    """True when the requested logical name is a configured alias."""

    return model in endpoint_set.model_aliases


def list_models_payload(
    endpoints: Iterable[EndpointConfig],
    healthy: Iterable[str],
    *,
    allowed_models: frozenset[str] | None = None,
) -> dict:
    """Build the OpenAI ``/v1/models`` payload without leaking endpoint URLs."""

    healthy_names = set(healthy)
    providers: dict[str, list[str]] = {}
    for endpoint in endpoints:
        if not endpoint.enabled:
            continue
        for model in endpoint.models:
            providers.setdefault(model, []).append(endpoint.name)
    data = [
        {
            "id": model,
            "object": "model",
            "created": MODEL_CREATED_TS,
            "owned_by": "tidal",
            "x_tidal_endpoints": [
                name for name in providers[model] if name in healthy_names
            ],
        }
        for model in sorted(providers)
        if allowed_models is None or model in allowed_models
    ]
    return {"object": "list", "data": data}