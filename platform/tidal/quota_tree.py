"""Hierarchical quota tree: ancestor-min inheritance and explainable denial.

Kubernetes ``ResourceQuota`` does not inherit; the authoritative limits live
in this pure domain object (Spec 10 §2.2.3).  A leaf may never exceed the
remaining headroom of any ancestor, and borrowing is allowed only while the
window is open, the parent has headroom and ``borrow_limit`` covers the
excess.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field

from tidal.errors import NotFound, ValidationError
from tidal.org import OrgUnit, validate_org_tree

EPS = 1e-9
_UNBOUNDED = math.inf
_METRIC_LABEL = {
    "concurrent": "max_concurrent",
    "cpu": "daily_cpu_hours",
    "tokens": "daily_tokens",
}


class OrgQuota(BaseModel):
    """Quota node keyed by org unit; ``None`` limits are unconstrained."""

    model_config = ConfigDict(frozen=True)

    org_unit_id: str = Field(min_length=1, max_length=128)
    parent_id: str | None = Field(default=None, max_length=128)
    max_concurrent: int | None = Field(default=None, ge=0)
    daily_cpu_hours: float | None = Field(default=None, ge=0.0)
    daily_tokens: int | None = Field(default=None, ge=0)
    weight: float = Field(default=1.0, gt=0.0)
    borrow_limit: float = Field(default=0.0, ge=0.0)


class Usage(BaseModel):
    model_config = ConfigDict(frozen=True)

    concurrent: int = Field(default=0, ge=0)
    cpu_hours: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)


class QuotaRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    concurrent: int = Field(default=1, ge=0)
    cpu_hours: float = Field(default=0.0, ge=0.0)
    tokens: int = Field(default=0, ge=0)
    borrow: bool = False


class QuotaRemaining(BaseModel):
    model_config = ConfigDict(frozen=True)

    concurrent: int = 0
    cpu_hours: float = 0.0
    tokens: int = 0


class EffectiveQuota(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_concurrent: int | None = None
    daily_cpu_hours: float | None = None
    daily_tokens: int | None = None
    weight: float = 1.0
    limiting_ancestor: str | None = None
    path: tuple[str, ...] = ()


class QuotaDecision(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed: bool
    limiting_ancestor: str | None = None
    remaining: QuotaRemaining = Field(default_factory=QuotaRemaining)
    borrowed: bool = False
    reason: str = "allowed"
    reason_chain: tuple[str, ...] = ()


class QuotaTree:
    """Immutable quota view with pure ``effective``/``check`` operations."""

    def __init__(
        self, units: Iterable[OrgUnit], quotas: Iterable[OrgQuota]
    ) -> None:
        unit_list = tuple(units)
        unit_map = {unit.id: unit for unit in unit_list}
        if len(unit_map) != len(unit_list):
            raise ValidationError("duplicate org unit id")
        validate_org_tree(unit_list)
        quota_map: dict[str, OrgQuota] = {}
        for quota in quotas:
            if quota.org_unit_id in quota_map:
                raise ValidationError(
                    f"duplicate quota for org unit {quota.org_unit_id}"
                )
            unit = unit_map.get(quota.org_unit_id)
            if unit is None:
                raise ValidationError(
                    f"quota references unknown org unit {quota.org_unit_id}"
                )
            if quota.parent_id is not None and quota.parent_id != unit.parent_id:
                raise ValidationError(
                    f"quota parent {quota.parent_id} disagrees with org unit parent"
                )
            quota_map[quota.org_unit_id] = quota
        self._units = MappingProxyType(unit_map)
        self._quotas = MappingProxyType(quota_map)

    @property
    def units(self) -> Mapping[str, OrgUnit]:
        return self._units

    @property
    def quotas(self) -> Mapping[str, OrgQuota]:
        return self._quotas

    def ancestor_chain(self, org_unit_id: str) -> tuple[OrgUnit, ...]:
        """Return ancestors root-first, including the requested unit."""

        unit = self._units.get(org_unit_id)
        if unit is None:
            raise NotFound(f"org unit not found: {org_unit_id}")
        chain: list[OrgUnit] = []
        current: OrgUnit | None = unit
        seen: set[str] = set()
        while current is not None:
            if current.id in seen:
                raise ValidationError(f"cycle detected at org unit {current.id}")
            seen.add(current.id)
            chain.append(current)
            current = (
                self._units.get(current.parent_id)
                if current.parent_id is not None
                else None
            )
        chain.reverse()
        return tuple(chain)

    def effective(self, org_unit_id: str) -> EffectiveQuota:
        """Ancestor-min of configured limits (ignores current usage)."""

        chain = self.ancestor_chain(org_unit_id)
        quotas = [
            (unit, self._quotas[unit.id])
            for unit in chain
            if unit.id in self._quotas
        ]
        max_concurrent = _min_optional(
            quota.max_concurrent for _, quota in quotas
        )
        cpu = _min_optional(quota.daily_cpu_hours for _, quota in quotas)
        tokens = _min_optional(quota.daily_tokens for _, quota in quotas)
        limiting = _limiting_unit(quotas)
        weight = quotas[-1][1].weight if quotas else 1.0
        return EffectiveQuota(
            max_concurrent=max_concurrent,
            daily_cpu_hours=cpu,
            daily_tokens=tokens,
            weight=weight,
            limiting_ancestor=limiting,
            path=tuple(unit.id for unit in chain),
        )

    def check(
        self,
        org_unit_id: str,
        usage: Usage | Mapping[str, Usage],
        requested: QuotaRequest,
        *,
        window_open: bool = False,
    ) -> QuotaDecision:
        """Check a request against every ancestor's remaining headroom."""

        evaluation = self._evaluate(
            self.ancestor_chain(org_unit_id), usage, requested, window_open
        )
        return _decision(evaluation)

    def _evaluate(
        self,
        chain: tuple[OrgUnit, ...],
        usage: Usage | Mapping[str, Usage],
        requested: QuotaRequest,
        window_open: bool,
    ) -> _Evaluation:
        remaining = {
            "concurrent": _UNBOUNDED,
            "cpu": _UNBOUNDED,
            "tokens": _UNBOUNDED,
        }
        limiting = {"concurrent": None, "cpu": None, "tokens": None}
        violations: list[str] = []
        violated_by: list[str] = []
        borrowed = False
        for unit in chain:
            quota = self._quotas.get(unit.id)
            if quota is None:
                continue
            used = _usage_for(usage, unit.id)
            for metric, limit, used_value, requested_value in _checks(
                quota, used, requested
            ):
                if limit is None:
                    continue
                rem = float(limit) - float(used_value)
                if rem < remaining[metric]:
                    remaining[metric] = rem
                    limiting[metric] = unit.id
                projected = float(used_value) + float(requested_value)
                if projected <= float(limit) + EPS:
                    continue
                if self._borrow_ok(
                    unit, quota, metric, projected, usage, window_open, requested.borrow
                ):
                    borrowed = True
                    continue
                violated_by.append(unit.id)
                violations.append(
                    f"{unit.id}:{_METRIC_LABEL[metric]} "
                    f"{_fmt(used_value)}+{_fmt(requested_value)}>{_fmt(limit)}"
                )
        return _Evaluation(
            remaining=remaining,
            limiting=limiting,
            violations=tuple(violations),
            violated_by=tuple(violated_by),
            borrowed=borrowed,
        )

    def _borrow_ok(
        self,
        unit: OrgUnit,
        quota: OrgQuota,
        metric: str,
        projected: float,
        usage: Usage | Mapping[str, Usage],
        window_open: bool,
        requested_borrow: bool,
    ) -> bool:
        if not requested_borrow or not window_open or quota.borrow_limit <= 0.0:
            return False
        limit = quota_daily_limit(quota, metric)
        if limit is None:  # pragma: no cover - caller only calls for numeric limits
            return False
        if projected > float(limit) + quota.borrow_limit + EPS:
            return False
        return self._parent_has_headroom(unit, metric, usage)

    def _parent_has_headroom(
        self,
        unit: OrgUnit,
        metric: str,
        usage: Usage | Mapping[str, Usage],
    ) -> bool:
        parent_id = unit.parent_id
        while parent_id is not None:
            parent_quota = self._quotas.get(parent_id)
            if parent_quota is not None:
                limit = quota_daily_limit(parent_quota, metric)
                if limit is None:
                    return True
                used = _usage_for(usage, parent_id)
                return float(limit) - _metric_used(used, metric) > EPS
            parent = self._units.get(parent_id)
            parent_id = parent.parent_id if parent is not None else None
        return False


@dataclass(frozen=True)
class _Evaluation:
    remaining: dict[str, float]
    limiting: dict[str, str | None]
    violations: tuple[str, ...]
    violated_by: tuple[str, ...]
    borrowed: bool


def _checks(quota: OrgQuota, used: Usage, requested: QuotaRequest):
    return (
        ("concurrent", quota.max_concurrent, float(used.concurrent), requested.concurrent),
        ("cpu", quota.daily_cpu_hours, used.cpu_hours, requested.cpu_hours),
        ("tokens", quota.daily_tokens, float(used.tokens), requested.tokens),
    )


def _decision(evaluation: _Evaluation) -> QuotaDecision:
    if evaluation.violations:
        return QuotaDecision(
            allowed=False,
            limiting_ancestor=evaluation.violated_by[0],
            remaining=_remaining(evaluation.remaining),
            borrowed=False,
            reason="quota_exceeded",
            reason_chain=evaluation.violations,
        )
    return QuotaDecision(
        allowed=True,
        limiting_ancestor=_binding_ancestor(evaluation.limiting),
        remaining=_remaining(evaluation.remaining),
        borrowed=evaluation.borrowed,
        reason="allowed",
    )


def quota_daily_limit(quota: OrgQuota, metric: str) -> int | float | None:
    if metric == "concurrent":
        return quota.max_concurrent
    if metric == "cpu":
        return quota.daily_cpu_hours
    if metric == "tokens":
        return quota.daily_tokens
    raise ValueError(f"unknown metric {metric!r}")  # pragma: no cover


def _fmt(value: float | int) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _metric_used(usage: Usage, metric: str) -> float:
    if metric == "concurrent":
        return float(usage.concurrent)
    if metric == "cpu":
        return usage.cpu_hours
    return float(usage.tokens)


def _usage_for(usage: Usage | Mapping[str, Usage], unit_id: str) -> Usage:
    if isinstance(usage, Usage):
        return usage
    return usage.get(unit_id, Usage())


def _min_optional(values: Iterable[int | float | None]) -> int | float | None:
    present = [value for value in values if value is not None]
    return min(present) if present else None


def _limiting_unit(
    quotas: list[tuple[OrgUnit, OrgQuota]],
) -> str | None:
    if not quotas:
        return None
    return min(
        quotas,
        key=lambda item: (
            item[1].daily_cpu_hours
            if item[1].daily_cpu_hours is not None
            else _UNBOUNDED,
            item[1].max_concurrent
            if item[1].max_concurrent is not None
            else _UNBOUNDED,
            item[1].daily_tokens
            if item[1].daily_tokens is not None
            else _UNBOUNDED,
        ),
    )[0].id


def _binding_ancestor(limiting: dict[str, str | None]) -> str | None:
    for metric in ("cpu", "concurrent", "tokens"):
        if limiting.get(metric) is not None:
            return limiting[metric]
    return None


def _remaining(values: dict[str, float]) -> QuotaRemaining:
    cpu = values["cpu"]
    tokens = values["tokens"]
    concurrent = values["concurrent"]
    return QuotaRemaining(
        concurrent=0 if concurrent == _UNBOUNDED else max(0, int(concurrent)),
        cpu_hours=0.0 if cpu == _UNBOUNDED else max(0.0, float(cpu)),
        tokens=0 if tokens == _UNBOUNDED else max(0, int(tokens)),
    )