"""Configurable scheduling policy: priority bands, volume control, pause state.

E7a answers the user's priority/volume questions with frozen, clock-injected
domain models (Spec 12 §1/§2/§4).  The scheduler hot-loads a
:class:`SchedulingPolicy` from PG every cycle; the apiserver edits it.  All
helpers are pure so ordering and slot arithmetic are unit-testable without a
database or Kubernetes.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import (
    AliasChoices,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

from tidal.errors import ValidationError
from tidal.models import require_aware
from tidal.org import DataLevel

#: The Task model default; policy ``task_type_defaults`` only replace this
#: value so an explicitly chosen priority is never silently overridden.
MODEL_DEFAULT_PRIORITY = 50
ALLOWED_MATCH_KEYS = frozenset({"task_type", "bu", "priority_min", "clearance"})
DEFAULT_BAND_WEIGHT = 1.0
EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
CLEARANCE_LEVELS = frozenset({"L1", "L2", "L3", "L4"})


def _clearance_rank(value: DataLevel | str) -> int:
    try:
        return DataLevel(str(getattr(value, "value", value)).upper()).rank
    except ValueError as exc:  # pragma: no cover - validated at the boundary
        raise ValidationError(f"invalid clearance: {value!r}") from exc


class PriorityBand(BaseModel):
    """A named priority class with a weight and an all-conditions match."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str = Field(min_length=1, max_length=64)
    weight: float = Field(gt=0.0)
    match: dict[str, Any] = Field(default_factory=dict)
    preempt_lower: bool = False

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("band name must not be blank")
        if any(char.isspace() for char in cleaned):
            raise ValueError("band name must not contain whitespace")
        return cleaned

    @field_validator("match")
    @classmethod
    def _validate_match(cls, value: dict[str, Any]) -> dict[str, Any]:
        unknown = set(value) - ALLOWED_MATCH_KEYS
        if unknown:
            raise ValueError(f"unknown match keys: {sorted(unknown)}")
        if "task_type" in value and not (
            isinstance(value["task_type"], str) and value["task_type"]
        ):
            raise ValueError("match.task_type must be a non-empty string")
        if "bu" in value and not (isinstance(value["bu"], str) and value["bu"]):
            raise ValueError("match.bu must be a non-empty string")
        if "priority_min" in value:
            priority = value["priority_min"]
            if not isinstance(priority, int) or isinstance(priority, bool):
                raise ValueError("match.priority_min must be an integer")
            if not 0 <= priority <= 100:
                raise ValueError("match.priority_min must be within 0..100")
        if "clearance" in value:
            clearance = value["clearance"]
            if not isinstance(clearance, str) or clearance.upper() not in CLEARANCE_LEVELS:
                raise ValueError("match.clearance must be one of L1..L4")
            value = {**value, "clearance": clearance.upper()}
        return value

    def matches(
        self,
        *,
        task_type: str | None,
        bu: str | None,
        priority: int,
        clearance: DataLevel | str | None,
    ) -> bool:
        if "task_type" in self.match and self.match["task_type"] != (task_type or ""):
            return False
        if "bu" in self.match and self.match["bu"] != (bu or ""):
            return False
        if "priority_min" in self.match and priority < int(self.match["priority_min"]):
            return False
        if "clearance" in self.match:
            probe = clearance if clearance is not None else DataLevel.L1
            if _clearance_rank(probe) < _clearance_rank(self.match["clearance"]):
                return False
        return True


DEFAULT_PRIORITY_BANDS: tuple[PriorityBand, ...] = (
    PriorityBand(name="P0", weight=100.0, match={"priority_min": 90}),
    PriorityBand(name="P1", weight=50.0, match={"priority_min": 50}),
    PriorityBand(name="P2", weight=10.0, match={}),
)
#: task_type -> index into ``priority_bands`` (console "默认 Band" editor).
DEFAULT_TASK_TYPE_BANDS: dict[str, int] = {
    "code_dev": 1,
    "code_eval": 1,
    "review": 1,
    "doc": 2,
    "data": 1,
}
_FALLBACK_BAND = PriorityBand(name="default", weight=DEFAULT_BAND_WEIGHT, match={})


class TenantVolume(BaseModel):
    """Per-tenant overrides; ``None`` inherits the global setting.

    ``rate`` is the per-cycle admission rate exposed by the console;
    ``rate_per_cycle`` remains available as an input alias and read property.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", populate_by_name=True)

    max_concurrent: int | None = Field(default=None, ge=0)
    rate: int | None = Field(
        default=None, ge=0, validation_alias=AliasChoices("rate", "rate_per_cycle")
    )

    @property
    def rate_per_cycle(self) -> int | None:
        return self.rate


class VolumeControl(BaseModel):
    """Dynamic volume limits applied before admission (Spec 12 §2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    global_concurrency_cap: int = Field(default=10000, ge=0)
    admission_rate_per_cycle: int = Field(default=500, ge=0)
    cycle_interval_s: int = Field(default=5, gt=0)
    density_cap_per_node: int = Field(default=96, gt=0)
    batch_max: int = Field(default=500, ge=0)
    per_tenant_overrides: dict[str, TenantVolume] = Field(default_factory=dict)
    global_paused: bool = False
    paused_tenants: tuple[str, ...] = ()
    drain_on_pause: bool = False

    @field_validator("paused_tenants")
    @classmethod
    def _validate_paused(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        unique: list[str] = []
        for tenant_id in value:
            if not tenant_id or not tenant_id.strip():
                raise ValueError("paused tenant ids must not be blank")
            if tenant_id not in unique:
                unique.append(tenant_id)
        return tuple(unique)

    def tenant_volume(self, tenant_id: str) -> TenantVolume | None:
        return self.per_tenant_overrides.get(tenant_id)

    def tenant_concurrency_cap(self, tenant_id: str, default: int) -> int:
        override = self.tenant_volume(tenant_id)
        if override is None or override.max_concurrent is None:
            return default
        return override.max_concurrent

    def tenant_rate(self, tenant_id: str) -> int:
        override = self.tenant_volume(tenant_id)
        if override is None or override.rate is None:
            return self.admission_rate_per_cycle
        return override.rate

    def is_paused(self, tenant_id: str | None = None) -> bool:
        if self.global_paused:
            return True
        return tenant_id is not None and tenant_id in self.paused_tenants

    def pause(self, *, tenant_id: str | None = None, drain: bool = False) -> VolumeControl:
        if tenant_id is None:
            return self.model_copy(
                update={"global_paused": True, "drain_on_pause": drain}
            )
        if tenant_id in self.paused_tenants:
            return self.model_copy(update={"drain_on_pause": self.drain_on_pause or drain})
        return self.model_copy(
            update={
                "paused_tenants": (*self.paused_tenants, tenant_id),
                "drain_on_pause": self.drain_on_pause or drain,
            }
        )

    def resume(self, *, tenant_id: str | None = None) -> VolumeControl:
        if tenant_id is None:
            # P3-10: per-tenant pauses may still be active; dropping the drain
            # flag here would silently stop draining them.
            return self.model_copy(
                update={
                    "global_paused": False,
                    "drain_on_pause": self.drain_on_pause
                    and bool(self.paused_tenants),
                }
            )
        remaining = tuple(
            paused for paused in self.paused_tenants if paused != tenant_id
        )
        return self.model_copy(
            update={
                "paused_tenants": remaining,
                "drain_on_pause": self.drain_on_pause and bool(remaining),
            }
        )


@dataclass(frozen=True)
class SlotDecision:
    """Result of the volume formula, with the limiting factor for explainability."""

    slots: int
    limiting: str
    headroom_slots: int
    global_remaining: int
    rate: int
    batch_max: int


def compute_slots(
    volume: VolumeControl, *, headroom_slots: int, active: int
) -> SlotDecision:
    """``slots = min(headroom x capacity, global_cap - active, rate, batch_max)``."""

    limit = max(0, int(headroom_slots))
    remaining = max(0, volume.global_concurrency_cap - max(0, int(active)))
    rate = max(0, volume.admission_rate_per_cycle)
    batch = max(0, volume.batch_max)
    if volume.global_paused:
        return SlotDecision(0, "paused", limit, remaining, rate, batch)
    candidates = (
        ("headroom", limit),
        ("global_cap", remaining),
        ("admission_rate", rate),
        ("batch_max", batch),
    )
    limiting, slots = min(candidates, key=lambda item: item[1])
    return SlotDecision(slots, limiting, limit, remaining, rate, batch)


class SchedulingPolicyDraft(BaseModel):
    """Editable subset of the policy (no id/version/audit metadata)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    priority_bands: tuple[PriorityBand, ...] = DEFAULT_PRIORITY_BANDS
    task_type_defaults: dict[str, int] = Field(
        default_factory=lambda: dict(DEFAULT_TASK_TYPE_BANDS)
    )
    bu_weights: dict[str, float] = Field(default_factory=dict)
    volume: VolumeControl = Field(default_factory=VolumeControl)
    mode: Literal["shadow", "enforce"] = "enforce"

    @field_validator("priority_bands")
    @classmethod
    def _validate_bands(
        cls, value: tuple[PriorityBand, ...]
    ) -> tuple[PriorityBand, ...]:
        if not value:
            raise ValueError("at least one priority band is required")
        names = [band.name for band in value]
        if len(set(names)) != len(names):
            raise ValueError("priority band names must be unique")
        return value

    @field_validator("task_type_defaults")
    @classmethod
    def _validate_defaults(cls, value: dict[str, int]) -> dict[str, int]:
        for task_type, band_index in value.items():
            if not task_type:
                raise ValueError("task_type_defaults keys must not be blank")
            if not isinstance(band_index, int) or isinstance(band_index, bool):
                raise ValueError("task_type_defaults values must be integers")
            if band_index < 0:
                raise ValueError("task_type_defaults values must be >= 0")
        return value

    @model_validator(mode="after")
    def _validate_default_band_indices(self) -> SchedulingPolicyDraft:
        for task_type, index in self.task_type_defaults.items():
            if index >= len(self.priority_bands):
                raise ValueError(
                    f"task_type_defaults[{task_type!r}]={index} is outside "
                    f"{len(self.priority_bands)} priority bands"
                )
        return self

    @field_validator("bu_weights")
    @classmethod
    def _validate_bu_weights(cls, value: dict[str, float]) -> dict[str, float]:
        for bu, weight in value.items():
            if not bu:
                raise ValueError("bu_weights keys must not be blank")
            if weight <= 0.0:
                raise ValueError("bu_weights values must be > 0")
        return value


class SchedulingPolicy(SchedulingPolicyDraft):
    """Frozen, versioned policy stored in PG and hot-loaded by the scheduler."""

    id: str = Field(default="default", min_length=1, max_length=64)
    updated_by: str = Field(default="system", min_length=1, max_length=128)
    updated_at: datetime = EPOCH
    version: int = Field(default=1, ge=0)

    @field_validator("updated_at")
    @classmethod
    def _validate_updated_at(cls, value: datetime) -> datetime:
        # P3-5: raise ValueError so pydantic produces its normal
        # ValidationError instead of leaking a raw domain error.
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("updated_at must be timezone-aware")
        return value

    @property
    def is_enforced(self) -> bool:
        return self.mode == "enforce"

    def band_for(
        self,
        *,
        task_type: str | None,
        bu: str | None,
        priority: int,
        clearance: DataLevel | str | None,
    ) -> PriorityBand:
        """Resolve a band: explicit task_type match, type default, then rules.

        The console's ``task_type_defaults`` maps a task type to a band index;
        it only applies while the task keeps the model-default priority so an
        explicitly chosen high priority can still reach a P0 band.
        """

        for band in self.priority_bands:
            if "task_type" in band.match and band.matches(
                task_type=task_type, bu=bu, priority=priority, clearance=clearance
            ):
                return band
        if (
            task_type is not None
            and priority == MODEL_DEFAULT_PRIORITY
            and task_type in self.task_type_defaults
        ):
            index = self.task_type_defaults[task_type]
            if 0 <= index < len(self.priority_bands):
                return self.priority_bands[index]
        for band in self.priority_bands:
            if band.match and band.matches(
                task_type=task_type, bu=bu, priority=priority, clearance=clearance
            ):
                return band
        for band in self.priority_bands:
            if not band.match:
                return band
        return _FALLBACK_BAND

    def band_weight_for(
        self,
        *,
        task_type: str | None,
        bu: str | None,
        priority: int,
        clearance: DataLevel | str | None,
    ) -> float:
        return self.band_for(
            task_type=task_type, bu=bu, priority=priority, clearance=clearance
        ).weight

    def tenant_weight(self, tenant_weight: float, bu: str | None) -> float:
        multiplier = self.bu_weights.get(bu or "", 1.0)
        return float(tenant_weight) * float(multiplier)

    def to_draft(self) -> SchedulingPolicyDraft:
        return SchedulingPolicyDraft(
            priority_bands=self.priority_bands,
            task_type_defaults=dict(self.task_type_defaults),
            bu_weights=dict(self.bu_weights),
            volume=self.volume,
            mode=self.mode,
        )

    def apply_draft(
        self, draft: SchedulingPolicyDraft, *, actor: str, now: datetime
    ) -> SchedulingPolicy:
        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")
        if not actor or not actor.strip():
            raise ValidationError("actor must not be blank")
        return self.model_copy(
            update={
                "priority_bands": draft.priority_bands,
                "task_type_defaults": dict(draft.task_type_defaults),
                "bu_weights": dict(draft.bu_weights),
                "volume": draft.volume,
                "mode": draft.mode,
                "updated_by": actor,
                "updated_at": now,
                "version": self.version + 1,
            }
        )

    def with_volume(
        self, volume: VolumeControl, *, actor: str, now: datetime
    ) -> SchedulingPolicy:
        return self.apply_draft(
            self.to_draft().model_copy(update={"volume": volume}),
            actor=actor,
            now=now,
        )

    @model_validator(mode="after")
    def _validate_version(self) -> SchedulingPolicy:
        if self.version < 1 and self.updated_at != EPOCH:
            raise ValueError("version 0 is reserved for the unsaved default policy")
        return self


def default_policy(
    *, now: datetime | None = None, updated_by: str = "system"
) -> SchedulingPolicy:
    """Built-in P0/P1/P2 policy used until an administrator saves an override."""

    return SchedulingPolicy(
        updated_by=updated_by or "system", updated_at=now or EPOCH
    )