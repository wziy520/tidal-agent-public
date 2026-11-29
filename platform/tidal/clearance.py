"""Classification clearance policy shared by submission, review and distribution.

Product decisions Q8/Q14 and the workflow contract (Spec 13) require that a
workflow's declared clearance is a *floor*:

* a caller may raise the classification, never lower it;
* L3/L4 artefacts need a reviewer other than the submitting owner;
* confidential (L3+) file tasks are not silently auto-synced on adoption, and
  L4 artefacts can never leave the platform via an export target.

The helpers here are pure/frozen so they can be unit-tested without I/O and
reused by the API server, review workbench and distributor.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

from pydantic import ValidationError as PydanticValidationError

from tidal.distribution import DistributionTarget
from tidal.errors import ValidationError
from tidal.org import DataLevel

Clearance = Literal["L1", "L2", "L3", "L4"]
CLEARANCE_LEVELS: tuple[str, ...] = ("L1", "L2", "L3", "L4")
CLEARANCE_RANK: dict[str, int] = {
    "L1": 1,
    "L2": 2,
    "L3": 3,
    "L4": 4,
}
# Template ``sensitivity`` values are the declarative counterpart of a level.
SENSITIVITY_CLEARANCE: dict[str, str] = {
    "public": "L1",
    "internal": "L2",
    "confidential": "L3",
}
EXPORT_DISTRIBUTION_KINDS: frozenset[str] = frozenset(
    {"git_push", "file_sync", "webhook"}
)
INDEPENDENT_REVIEW_RANK = CLEARANCE_RANK["L3"]

__all__ = [
    "CLEARANCE_LEVELS",
    "CLEARANCE_RANK",
    "Clearance",
    "EXPORT_DISTRIBUTION_KINDS",
    "SENSITIVITY_CLEARANCE",
    "can_decide_review",
    "can_view_review",
    "clearance_rank",
    "effective_clearance",
    "enforce_clearance_floor",
    "normalise_adoption_distribution",
    "normalise_clearance",
    "requires_independent_review",
    "REVIEWER_TITLE_KEYWORDS",
    "resolve_clearance",
    "resolve_reviewer",
    "select_org_reviewer",
]


def clearance_rank(value: Any) -> int:
    """Return the numeric rank for a level; invalid values fail closed."""

    raw = getattr(value, "value", value)
    text = str(raw or "").strip().upper()
    try:
        return CLEARANCE_RANK[text]
    except KeyError as exc:
        raise ValidationError(
            f"clearance must be one of L1..L4, got {raw!r}"
        ) from exc


def normalise_clearance(value: Any, *, field: str = "clearance") -> str:
    raw = getattr(value, "value", value)
    text = str(raw or "").strip().upper()
    if text not in CLEARANCE_RANK:
        raise ValidationError(f"{field} must be one of L1..L4, got {raw!r}")
    return text


def resolve_clearance(
    *,
    requested: Any = None,
    workflow: Any = None,
    template_sensitivity: Any = None,
    default: str = "L2",
) -> str:
    """Return the highest of default, workflow, template and requested levels."""

    levels = [normalise_clearance(default, field="default")]
    workflow_level = (
        workflow
        if isinstance(workflow, (str, DataLevel))
        else getattr(workflow, "clearance", None)
    )
    if workflow_level is not None:
        levels.append(normalise_clearance(workflow_level, field="workflow clearance"))
    sensitivity = str(template_sensitivity or "").strip().lower()
    if sensitivity:
        mapped = SENSITIVITY_CLEARANCE.get(sensitivity)
        if mapped is None:
            raise ValidationError(
                f"template sensitivity must be public/internal/confidential, "
                f"got {template_sensitivity!r}"
            )
        levels.append(mapped)
    if requested is not None:
        levels.append(normalise_clearance(requested, field="requested clearance"))
    return max(levels, key=clearance_rank)


def enforce_clearance_floor(requested: Any, floor: Any, *, field: str = "clearance") -> str:
    """Reject a downgrade below ``floor``; return the requested level or floor.

    A missing request is not a downgrade — it inherits the floor.
    """

    floor_level = normalise_clearance(floor, field="clearance floor")
    if requested is None:
        return floor_level
    requested_level = normalise_clearance(requested, field=field)
    if clearance_rank(requested_level) < clearance_rank(floor_level):
        raise ValidationError(
            f"{field} {requested_level} must not be lower than the workflow "
            f"clearance {floor_level}"
        )
    return requested_level


def effective_clearance(*, clearance: Any, data_level: Any) -> str:
    """Highest of the persisted floor and the ABAC data level.

    Pre-migration rows carry the column default ``L2`` while ``data_level``
    already records ``L3``/``L4``; consumers must never downgrade those.
    """

    return max(
        (
            normalise_clearance(clearance),
            normalise_clearance(data_level, field="data_level"),
        ),
        key=clearance_rank,
    )


def requires_independent_review(clearance: Any) -> bool:
    """L3/L4 deliverables must be reviewed by someone other than the owner."""

    return clearance_rank(clearance) >= INDEPENDENT_REVIEW_RANK


#: Membership titles that denote review authority inside an org unit.  The
#: match is case-insensitive and covers the English and Chinese titles used by
#: the 大型科技制造企业 org seeds (``data owner``, ``security reviewer``, ``审核人``,
#: ``负责人`` ...).  When no titled member exists the resolver falls back to a
#: deterministic active peer so a high-clearance task is never blocked merely
#: because HR has not written a title.
REVIEWER_TITLE_KEYWORDS: tuple[str, ...] = (
    "reviewer",
    "approver",
    "owner",
    "lead",
    "manager",
    "head",
    "审核",
    "审批",
    "复核",
    "负责人",
    "主管",
    "经理",
)


def _title_rank(title: str) -> int:
    lowered = (title or "").strip().lower()
    for index, keyword in enumerate(REVIEWER_TITLE_KEYWORDS):
        if keyword in lowered:
            return len(REVIEWER_TITLE_KEYWORDS) - index
    return 0


def select_org_reviewer(
    members: Iterable[Any],
    *,
    owner_uid: str,
    now: Any,
) -> str | None:
    """Choose an independent reviewer from the owner's org unit memberships.

    Pure and deterministic: titled active members win (highest keyword rank,
    then uid), otherwise any active peer.  The owner is never returned; an
    inactive/terminated membership is never a candidate.
    """

    candidates: list[tuple[int, str]] = []
    for membership in members:
        uid = str(getattr(membership, "uid", "") or "")
        if not uid or uid == owner_uid:
            continue
        is_active = getattr(membership, "is_active", None)
        if callable(is_active) and not is_active(now):
            continue
        title = str(getattr(membership, "title", "") or "")
        candidates.append((_title_rank(title), uid))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[1]))
    return candidates[0][1]


def resolve_reviewer(
    *,
    clearance: Any,
    owner_uid: str,
    tenant_owner_uid: str | None = None,
    requested: str | None = None,
    org_reviewer_uid: str | None = None,
) -> str | None:
    """Pick the reviewer for a high-clearance task; fail closed when impossible.

    Precedence: an explicitly requested reviewer, then an independent member
    resolved from the organisation directory, then the tenant owner.  The
    tenant owner is only a safe default when the submitter is not the tenant
    owner; when the submitter *is* the tenant owner, an explicit or directory
    reviewer is required so the "not only self-review" invariant holds.
    """

    level = normalise_clearance(clearance)
    if not requires_independent_review(level):
        return None
    candidate = (requested or "").strip() or None
    if candidate is None:
        org_candidate = (org_reviewer_uid or "").strip() or None
        if org_candidate == owner_uid:
            org_candidate = None
        candidate = org_candidate
    if candidate is None and tenant_owner_uid and tenant_owner_uid != owner_uid:
        candidate = tenant_owner_uid
    if candidate is None:
        raise ValidationError(
            f"{level} submissions require an independent reviewer_uid"
        )
    if candidate == owner_uid:
        raise ValidationError(
            f"{level} submissions require a reviewer other than the owner"
        )
    return candidate


def can_view_review(
    *, clearance: Any, owner_uid: str, reviewer_uid: str | None, actor_uid: str
) -> bool:
    if actor_uid == owner_uid:
        return True
    return bool(reviewer_uid) and actor_uid == reviewer_uid


def can_decide_review(
    *, clearance: Any, owner_uid: str, reviewer_uid: str | None, actor_uid: str
) -> bool:
    """L3/L4 decisions belong to the independent reviewer, L1/L2 to the owner.

    Rows created before the reviewer field existed (``reviewer_uid is None``)
    stay owner-decidable so an upgrade never bricks in-flight confidential
    work; every new high-clearance submission is required to name a reviewer.
    """

    if requires_independent_review(clearance):
        if reviewer_uid is None:
            return actor_uid == owner_uid
        return actor_uid == reviewer_uid and actor_uid != owner_uid
    return actor_uid == owner_uid


def _parse_targets(raw: Any) -> list[DistributionTarget]:
    if raw is None:
        return []
    if not isinstance(raw, Iterable) or isinstance(raw, (str, bytes, Mapping)):
        raise ValidationError("distribution must be a list of targets")
    targets: list[DistributionTarget] = []
    for item in raw:
        try:
            targets.append(
                item
                if isinstance(item, DistributionTarget)
                else DistributionTarget.model_validate(item)
            )
        except (PydanticValidationError, ValueError, TypeError) as exc:
            raise ValidationError(f"invalid distribution target: {exc}") from exc
    return targets


def normalise_adoption_distribution(
    *,
    clearance: Any,
    task_type: Any,
    file_task_types: Iterable[Any],
    existing: Any = None,
    held_back: Any = None,
    default_file_prefix: str | None = None,
) -> list[dict[str, Any]]:
    """Return adoption targets honouring the task clearance.

    * L1/L2 file tasks keep the product default (auto ``file_sync``).
    * L3 tasks are never auto-synced; explicit targets still pass the ABAC gate.
    * L4 tasks may not export at all (``console``-only adoption).
    """

    level = normalise_clearance(clearance)
    source = held_back if isinstance(held_back, list) and held_back else existing
    targets = _parse_targets(source)
    normalised: list[dict[str, Any]] = []
    for target in targets:
        if target.kind == "git_push":
            target = target.model_copy(update={"create_mr": True})
        if clearance_rank(level) >= CLEARANCE_RANK["L4"] and (
            target.kind in EXPORT_DISTRIBUTION_KINDS
        ):
            raise ValidationError(
                "L4 artefacts cannot be exported via "
                f"{target.kind}; console review only"
            )
        normalised.append(target.model_dump(mode="json"))
    if normalised:
        return normalised
    if clearance_rank(level) >= INDEPENDENT_REVIEW_RANK:
        # Confidential/secret files stay in the controlled workbench unless the
        # user explicitly configured an allowed target.
        return []
    try:
        is_file_task = task_type in file_task_types
    except TypeError:
        is_file_task = False
    if is_file_task and default_file_prefix:
        return [{"kind": "file_sync", "path_prefix": default_file_prefix}]
    return []