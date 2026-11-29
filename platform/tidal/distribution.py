"""Result-distribution and credential domain models (contract section 13).

All models are frozen and pure: state transitions return new instances and
never read the system clock.  Credential ciphertext fields are excluded from
``repr`` so accidental logging can never expose wrapped material.
"""

from __future__ import annotations

import fnmatch
import re
from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
from enum import Enum
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from tidal.errors import InvalidTransition, ValidationError
from tidal.models import require_aware

MAX_DISTRIBUTION_ATTEMPTS = 3
MAX_DISTRIBUTION_TARGETS = 10
_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9.-]*[a-z0-9])?$")
_PERIOD_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
_CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class CredentialPurpose(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    GIT_PUSH = "git_push"
    GIT_CLONE = "git_clone"
    MCP = "mcp"
    FILE_SYNC = "file_sync"
    WEBHOOK = "webhook"


class DistributionState(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    PENDING = "pending"
    DISTRIBUTING = "distributing"
    DELIVERED = "delivered"
    FAILED = "failed"
    CONFLICT_MR = "conflict_mr"


class SettlementState(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    PENDING = "pending"
    CONFIRMED = "confirmed"
    SETTLED = "settled"
    DISPUTED = "disputed"


DistributionKind = Literal["git_push", "file_sync", "webhook", "console"]
DISTRIBUTION_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"distributing"}),
    "distributing": frozenset({"delivered", "failed", "conflict_mr"}),
    "delivered": frozenset(),
    "failed": frozenset({"distributing"}),
    "conflict_mr": frozenset(),
}
SETTLEMENT_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"confirmed", "disputed"}),
    "confirmed": frozenset({"settled", "disputed"}),
    "settled": frozenset(),
    "disputed": frozenset({"confirmed"}),
}


def _require_aware_value(value: datetime | None, field: str) -> None:
    """Validator helper: raise ``ValueError`` (pydantic wraps it)."""

    if value is not None and (value.tzinfo is None or value.utcoffset() is None):
        raise ValueError(f"{field} must be timezone-aware")


def normalize_host(value: str) -> str:
    """Normalise a bare hostname; reject schemes, paths, userinfo and ports."""

    if not isinstance(value, str):
        raise ValidationError("host must be a string")
    host = value.strip().lower().rstrip(".")
    if not host or "://" in host or any(char in host for char in "/@:? #"):
        raise ValidationError(f"invalid host: {value!r}")
    if not _HOST_RE.match(host) or ".." in host:
        raise ValidationError(f"invalid host: {value!r}")
    return host


def validate_repo(value: str) -> str:
    if not isinstance(value, str) or not _REPO_RE.match(value) or ".." in value:
        raise ValidationError(f"invalid repository: {value!r}")
    return value


def validate_branch(value: str, *, allow_pattern: bool = False) -> str:
    if not isinstance(value, str) or not value or value.startswith("-") or ".." in value:
        raise ValidationError(f"invalid branch: {value!r}")
    if not _BRANCH_RE.match(value.replace("*", "")):
        raise ValidationError(f"invalid branch: {value!r}")
    if "*" in value and not allow_pattern:
        raise ValidationError(f"branch pattern is not allowed here: {value!r}")
    return value


def relative_path_segments(value: str) -> tuple[str, ...]:
    """Validate a user-space relative path prefix (no traversal/absolute paths)."""

    if not isinstance(value, str):
        raise ValidationError("path prefix must be a string")
    if not value or value.startswith(("/", "\\")) or "\\" in value:
        raise ValidationError(f"invalid path prefix: {value!r}")
    segments = tuple(value.split("/"))
    if any(seg in {"", ".", ".."} for seg in segments):
        raise ValidationError(f"invalid path prefix: {value!r}")
    for segment in segments:
        if not re.match(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$", segment):
            raise ValidationError(f"invalid path segment: {segment!r}")
    return segments


def validate_distribution_transition(current: Any, target: Any) -> None:
    _validate_transition(current, target, DISTRIBUTION_TRANSITIONS)


def validate_settlement_transition(current: Any, target: Any) -> None:
    _validate_transition(current, target, SETTLEMENT_TRANSITIONS)


def _validate_transition(
    current: Any, target: Any, table: dict[str, frozenset[str]]
) -> None:
    source = getattr(current, "value", current)
    destination = getattr(target, "value", target)
    if destination not in table.get(source, frozenset()):
        raise InvalidTransition(source, destination)


class Credential(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    purpose: CredentialPurpose
    host: str = Field(min_length=1)
    scope: dict[str, Any] = Field(default_factory=dict)
    ciphertext: bytes = Field(default=b"", repr=False)
    dek_wrapped: bytes = Field(default=b"", repr=False)
    status: Literal["active", "revoked", "expired"] = "active"
    expires_at: datetime | None = None
    created_at: datetime
    last_used_at: datetime | None = None

    def metadata_only(self) -> Credential:
        return self.model_copy(update={"ciphertext": b"", "dek_wrapped": b""})

    def is_active(self, now: datetime) -> bool:
        return self.status == "active" and (
            self.expires_at is None or now < self.expires_at
        )

    def revoked(self) -> Credential:
        return self.model_copy(update={"status": "revoked"})

    def expired(self) -> Credential:
        return self.model_copy(update={"status": "expired"})

    def used(self, now: datetime) -> Credential:
        return self.model_copy(update={"last_used_at": now})


class DistributionTarget(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: DistributionKind
    host: str | None = None
    repo: str | None = None
    branch: str | None = None
    create_mr: bool = True
    mr_title: str | None = Field(default=None, max_length=200)
    path_prefix: str | None = None
    webhook_url: str | None = None

    @field_validator("host")
    @classmethod
    def _normalise_host(cls, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            return normalize_host(value)
        except ValidationError as exc:
            raise ValueError(str(exc)) from exc

    @model_validator(mode="after")
    def _validate_shape(self) -> DistributionTarget:
        if self.kind == "git_push":
            if not self.host or not self.repo or not self.branch:
                raise ValueError("git_push requires host, repo and branch")
            try:
                validate_repo(self.repo)
                validate_branch(self.branch)
            except ValidationError as exc:
                raise ValueError(str(exc)) from exc
        elif self.kind == "file_sync":
            if not self.path_prefix:
                raise ValueError("file_sync requires path_prefix")
            try:
                relative_path_segments(self.path_prefix)
            except ValidationError as exc:
                raise ValueError(str(exc)) from exc
        elif self.kind == "webhook":
            if not self.webhook_url:
                raise ValueError("webhook requires webhook_url")
            parsed = urlsplit(self.webhook_url)
            if (
                parsed.scheme not in {"http", "https"}
                or not parsed.hostname
                or parsed.username is not None
                or parsed.password is not None
                or parsed.fragment
            ):
                raise ValueError("webhook_url must be a plain http(s) URL")
            if self.host is not None and self.host != parsed.hostname.lower().rstrip("."):
                raise ValueError("webhook host does not match webhook_url")
        return self


class DistributionRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    target: DistributionTarget
    state: Literal[
        "pending", "distributing", "delivered", "failed", "conflict_mr"
    ] = "pending"
    attempts: int = Field(default=0, ge=0)
    result_ref: str | None = None
    error: str | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_timestamps(self) -> DistributionRecord:
        _require_aware_value(self.created_at, "created_at")
        _require_aware_value(self.updated_at, "updated_at")
        return self

    def transition(
        self,
        to: DistributionState | str,
        now: datetime,
        *,
        result_ref: str | None = None,
        error: str | None = None,
    ) -> DistributionRecord:
        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")
        try:
            target = DistributionState(to).value
        except ValueError as exc:
            raise InvalidTransition(self.state, to) from exc
        validate_distribution_transition(self.state, target)
        attempts = self.attempts
        if target == "distributing":
            if self.attempts >= MAX_DISTRIBUTION_ATTEMPTS:
                raise InvalidTransition(
                    self.state, target, "distribution retry budget exhausted"
                )
            attempts += 1
        if target in {"delivered", "conflict_mr"} and not result_ref:
            raise ValidationError(f"{target} requires result_ref")
        if target == "failed" and not error:
            raise ValidationError("failed requires error")
        return self.model_copy(
            update={
                "state": target,
                "attempts": attempts,
                "result_ref": result_ref if result_ref is not None else self.result_ref,
                "error": error,
                "updated_at": now,
            }
        )


class SettlementRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    tenant_id: str = Field(min_length=1)
    period: str
    cpu_hours: float = Field(ge=0.0)
    tokens: int = Field(ge=0)
    task_count: int = Field(ge=0)
    amount: Decimal = Field(ge=Decimal("0"))
    currency: str = "CNY"
    state: Literal["pending", "confirmed", "settled", "disputed"] = "pending"
    confirmed_by: str | None = None
    settled_at: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_timestamps(self) -> SettlementRecord:
        _require_aware_value(self.created_at, "created_at")
        _require_aware_value(self.updated_at, "updated_at")
        _require_aware_value(self.settled_at, "settled_at")
        return self

    @field_validator("period")
    @classmethod
    def _validate_period(cls, value: str) -> str:
        if not _PERIOD_RE.match(value):
            raise ValueError("period must be YYYY-MM")
        return value

    @field_validator("currency")
    @classmethod
    def _validate_currency(cls, value: str) -> str:
        if not _CURRENCY_RE.match(value):
            raise ValueError("currency must be an ISO-4217 code")
        return value

    def transition(
        self, to: SettlementState | str, now: datetime, *, actor: str
    ) -> SettlementRecord:
        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")
        if not actor:
            raise ValidationError("settlement transition requires an actor")
        try:
            target = SettlementState(to).value
        except ValueError as exc:
            raise InvalidTransition(self.state, to) from exc
        validate_settlement_transition(self.state, target)
        updates: dict[str, Any] = {"state": target, "updated_at": now}
        if target == "confirmed":
            updates["confirmed_by"] = actor
        if target == "settled":
            updates["settled_at"] = now
        return self.model_copy(update=updates)


class NotificationPreference(BaseModel):
    model_config = ConfigDict(frozen=True)

    uid: str = Field(min_length=1)
    channels: list[Literal["im", "email", "inapp"]] = Field(
        default_factory=lambda: ["inapp"]
    )
    events: list[str] = Field(default_factory=list)
    im_webhook: str | None = None
    email: str | None = None

    @model_validator(mode="after")
    def _validate_channels(self) -> NotificationPreference:
        if len(set(self.channels)) != len(self.channels):
            raise ValueError("notification channels must be unique")
        if "im" in self.channels:
            if not self.im_webhook:
                raise ValueError("im channel requires im_webhook")
            parsed = urlsplit(self.im_webhook)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                raise ValueError("im_webhook must be an http(s) URL")
        if "email" in self.channels and (not self.email or "@" not in self.email):
            raise ValueError("email channel requires a valid email")
        if any(not event for event in self.events):
            raise ValueError("event filters must not be empty")
        return self

    def wants(self, event: str) -> bool:
        if not self.events:
            return True
        return any(fnmatch.fnmatchcase(event, pattern) for pattern in self.events)


def _repo_reference(value: str) -> tuple[str, str] | None:
    """Parse a git reference into ``(host, repo_path)``.

    Accepts ``https://host/org/repo.git``, ``git@host:org/repo.git`` and the
    13b bare form ``host/org/repo.git``.  A plain repository path (``org/repo``)
    carries no host and is rejected: guessing a host would leak writes to the
    wrong server.
    """

    text = value.strip()
    if not text:
        return None
    if text.startswith("git@") and ":" in text:
        host, _, path = text[4:].partition(":")
    elif "://" in text:
        parsed = urlsplit(text)
        host = parsed.hostname or ""
        path = parsed.path.lstrip("/")
    else:
        first, separator, rest = text.partition("/")
        if not separator or "." not in first:
            return None
        host, path = first, rest
    path = path.strip().strip("/")
    if path.endswith(".git"):
        path = path[:-4]
    host = host.strip().lower()
    if not host or not path:
        return None
    try:
        return normalize_host(host), validate_repo(path)
    except ValidationError:
        return None


def _param_sources(params: Mapping[str, Any]) -> tuple[Mapping[str, Any], ...]:
    """Business params plus the nested repo references used by workflows.

    Legacy code tasks carry ``repo_url``/``ref`` at the top level.  大型科技制造企业
    workflow definitions use ``repo: {url, ref}``, ``mr_ref.repo``,
    ``doc_repo`` or ``rtl_repo``.  Submission-time distribution completion reads
    all of them so a bare ``git_push`` can still default to an MR.
    """

    sources: list[Mapping[str, Any]] = [params]
    original = params.get("original_params")
    if isinstance(original, Mapping):
        sources.append(original)
    for key in ("repo", "mr_ref", "doc_repo", "rtl_repo"):
        value = params.get(key)
        if isinstance(value, Mapping):
            sources.append(value)
    return tuple(sources)


def repo_coordinates_from_params(
    params: Mapping[str, Any],
) -> tuple[str, str, str] | None:
    """Repository coordinates ``(host, repo, branch)`` for a default MR."""

    sources = _param_sources(params)

    def _first(*keys: str) -> Any:
        for source in sources:
            for key in keys:
                value = source.get(key)
                if value not in (None, "", [], {}):
                    return value
        return None

    host = _first("git_host", "host")
    repo = _first("repo_path", "repository", "repo_name")
    branch = _first("branch", "ref")
    for source in sources:
        for key in ("repo_url", "url", "repo", "repository_url"):
            candidate = source.get(key)
            if not isinstance(candidate, str) or not candidate.strip():
                continue
            parsed = _repo_reference(candidate)
            if parsed is None:
                continue
            if not isinstance(host, str) or not host.strip():
                host = parsed[0]
            if not isinstance(repo, str) or not repo.strip():
                repo = parsed[1]
            break
        if isinstance(host, str) and host.strip() and isinstance(repo, str) and repo.strip():
            break
    if not isinstance(host, str) or not host.strip():
        return None
    if not isinstance(repo, str) or not repo.strip():
        return None
    selected = branch if isinstance(branch, str) and branch.strip() else "main"
    try:
        return normalize_host(host), validate_repo(repo), validate_branch(selected)
    except ValidationError:
        return None


def infer_distribution_target(
    kind: str,
    params: Mapping[str, Any],
    *,
    default_file_prefix: str,
) -> dict[str, Any] | None:
    """Complete one workflow-declared bare distribution kind.

    Returns ``None`` when the submission does not carry enough information
    (for example ``git_push`` without repository coordinates), so callers can
    fail closed with a precise validation error instead of silently dropping a
    delivery the workflow promised.
    """

    if kind == "git_push":
        coords = repo_coordinates_from_params(params)
        if coords is None:
            return None
        host, repo, branch = coords
        return {
            "kind": "git_push",
            "host": host,
            "repo": repo,
            "branch": branch,
            "create_mr": True,
        }
    if kind == "file_sync":
        sources = _param_sources(params)
        prefix = None
        for source in sources:
            for key in ("path_prefix", "output_prefix", "target_prefix", "output_path"):
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    prefix = value.strip()
                    break
            if prefix is not None:
                break
        candidate = prefix or default_file_prefix
        try:
            relative_path_segments(candidate)
        except ValidationError:
            return None
        return {"kind": "file_sync", "path_prefix": candidate}
    if kind == "webhook":
        sources = _param_sources(params)
        for source in sources:
            for key in ("webhook_url", "notify_url"):
                value = source.get(key)
                if isinstance(value, str) and value.startswith(("http://", "https://")):
                    return {"kind": "webhook", "webhook_url": value}
        return None
    if kind == "console":
        return {"kind": "console"}
    return None


def distribution_targets_from_params(params: dict[str, Any]) -> list[DistributionTarget]:
    raw = params.get("distribution")
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValidationError("distribution must be a list of targets")
    if len(raw) > MAX_DISTRIBUTION_TARGETS:
        raise ValidationError("too many distribution targets")
    targets: list[DistributionTarget] = []
    for item in raw:
        try:
            targets.append(
                item if isinstance(item, DistributionTarget) else DistributionTarget.model_validate(item)
            )
        except (ValueError, TypeError) as exc:
            raise ValidationError(f"invalid distribution target: {exc}") from exc
    return targets


def context_refs_from_params(params: dict[str, Any]) -> tuple[str, ...]:
    raw = params.get("context_refs")
    if raw is None:
        return ()
    if not isinstance(raw, list) or not raw:
        raise ValidationError("context_refs must be a non-empty list")
    refs: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValidationError("context_refs entries must be non-empty strings")
        refs.append(item)
    return tuple(refs)