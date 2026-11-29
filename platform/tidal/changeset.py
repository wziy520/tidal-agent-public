"""Multi-repository changeset domain (spec 10 section 5.2).

A *distribution plan* is one multi-repo change intent; every target repo gets
its own :class:`Changeset` with an independent state, retry budget and audit
trail.  All models are frozen and pure: transitions return new instances, never
read the clock, and reject illegal edges with :class:`InvalidTransition`.

The legacy single-target :mod:`tidal.distribution` models are untouched; this
module is additive.
"""

from __future__ import annotations

import fnmatch
import hashlib
import re
from datetime import datetime
from enum import Enum
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from tidal.distribution import (
    Credential,
    CredentialPurpose,
    validate_branch,
    validate_repo,
)
from tidal.errors import InvalidTransition, ValidationError
from tidal.models import require_aware

MAX_CHANGESET_ATTEMPTS = 3
MAX_BATCH_TARGETS = 500
MAX_RATE_LIMIT_PER_HOST = 100
_CHANGE_HASH_RE = re.compile(r"^[0-9a-f]{8,64}$")
_PLACEHOLDER_RE = re.compile(r"\{([a-z_]+)\}")
_CHANGE_SOURCE_RE = re.compile(r"^[a-z]+:[A-Za-z0-9_./-]+$")
_SAFE_CHANGE_SOURCE_PREFIXES = ("artifact:", "files:", "patch:")
SAMPLE_TASK_ID = "0" * 32


class ChangesetState(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    PENDING = "pending"
    PREVIEWING = "previewing"
    PREVIEWED = "previewed"
    QUEUED = "queued"
    EXECUTING = "executing"
    OPEN = "open"
    MERGED = "merged"
    CLOSED = "closed"
    FAILED = "failed"
    SKIPPED = "skipped"


class PlanState(str, Enum):  # noqa: UP042 - contract mandates str, Enum
    DRAFT = "draft"
    PREVIEWING = "previewing"
    PREVIEWED = "previewed"
    EXECUTING = "executing"
    DELIVERED = "delivered"
    PARTIAL = "partial"
    FAILED = "failed"
    CANCELLED = "cancelled"


CHANGESET_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"previewing", "queued", "failed", "skipped"}),
    "previewing": frozenset({"previewed", "failed", "skipped"}),
    "previewed": frozenset({"queued", "failed", "skipped"}),
    "queued": frozenset({"executing", "failed", "skipped"}),
    "executing": frozenset({"open", "failed"}),
    "open": frozenset({"merged", "closed"}),
    "merged": frozenset(),
    "closed": frozenset(),
    "failed": frozenset({"queued", "skipped"}),
    "skipped": frozenset(),
}
PLAN_TRANSITIONS: dict[str, frozenset[str]] = {
    "draft": frozenset({"previewing", "cancelled"}),
    "previewing": frozenset({"previewed", "failed", "cancelled"}),
    "previewed": frozenset({"previewing", "executing", "cancelled"}),
    "executing": frozenset({"delivered", "partial", "failed"}),
    "partial": frozenset({"executing", "cancelled"}),
    "delivered": frozenset(),
    "failed": frozenset({"executing", "cancelled"}),
    "cancelled": frozenset(),
}

SUCCESS_STATES = frozenset(
    {ChangesetState.OPEN, ChangesetState.MERGED, ChangesetState.CLOSED,
     ChangesetState.SKIPPED}
)
TERMINAL_CHANGESET_STATES = frozenset(
    {ChangesetState.MERGED, ChangesetState.CLOSED, ChangesetState.SKIPPED}
)


def _value(state: Any) -> str:
    return getattr(state, "value", str(state))


def _validate_edge(current: Any, target: Any, table: dict[str, frozenset[str]]) -> str:
    source = _value(current)
    destination = _value(target)
    if destination not in table.get(source, frozenset()):
        raise InvalidTransition(source, destination)
    return destination


def render_head_branch(
    template: str, *, repo: str, task_id: str, change_hash: str
) -> str:
    """Render a head-branch template with a closed set of placeholders."""

    values = {
        "repo": repo,
        "repo_name": repo.rsplit("/", 1)[-1],
        "task_id": task_id[:8],
        "change_hash": change_hash,
    }
    unknown = set(_PLACEHOLDER_RE.findall(template)) - set(values)
    if unknown:
        raise ValidationError(f"unknown branch placeholders: {sorted(unknown)}")
    rendered = _PLACEHOLDER_RE.sub(lambda match: values[match.group(1)], template)
    return validate_branch(rendered)


def change_hash_for(task_id: str, change_source: str) -> str:
    """Stable identity of one change applied to every target repo."""

    material = f"{task_id}|{change_source}".encode()
    return hashlib.sha256(material).hexdigest()[:16]


def changeset_id_for(
    plan_id: str, repo: str, base_branch: str, change_hash: str
) -> str:
    material = f"{plan_id}|{repo}|{base_branch}|{change_hash}".encode()
    return hashlib.sha256(material).hexdigest()[:32]


def plan_id_for(task_id: str, targets: tuple[ChangesetTarget, ...]) -> str:
    canonical = "|".join(
        f"{t.repo}@{t.base_branch}:{t.head_branch}:{t.change_hash}" for t in targets
    )
    return hashlib.sha256(f"{task_id}|{canonical}".encode()).hexdigest()[:32]


def validate_change_source(value: str) -> str:
    """Accept only declarative artifact mapping rules, never arbitrary scripts."""

    if not isinstance(value, str) or not value:
        raise ValidationError("change_source must be a non-empty string")
    if any(ord(char) < 0x20 for char in value) or ".." in value:
        raise ValidationError("change_source must not contain control characters or '..'")
    if not value.startswith(_SAFE_CHANGE_SOURCE_PREFIXES):
        raise ValidationError(
            "change_source must be one of artifact:/files:/patch: mapping rules"
        )
    if not _CHANGE_SOURCE_RE.match(value):
        raise ValidationError("change_source contains unsupported characters")
    return value


_BRANCH_PLACEHOLDERS = frozenset({"repo", "repo_name", "task_id", "change_hash"})


def _validate_branch_template(value: str) -> str:
    if not isinstance(value, str) or not value:
        raise ValidationError("head_branch_template must not be empty")
    if value != value.strip():
        raise ValidationError("head_branch_template must not have surrounding spaces")
    unknown = set(_PLACEHOLDER_RE.findall(value)) - _BRANCH_PLACEHOLDERS
    if unknown:
        raise ValidationError(f"unknown branch placeholders: {sorted(unknown)}")
    # Validate a fully rendered sample so `{...}` placeholders cannot smuggle
    # traversal or shell metacharacters past the branch validator.
    rendered = _PLACEHOLDER_RE.sub("sample", value)
    if "{" in rendered or "}" in rendered:
        raise ValidationError("head_branch_template has a malformed placeholder")
    validate_branch(rendered)
    return value


class ChangesetTarget(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repo: str
    base_branch: str
    head_branch: str
    change_hash: str
    draft: bool = True
    title: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def _validate_target(self) -> ChangesetTarget:
        validate_repo(self.repo)
        validate_branch(self.base_branch)
        validate_branch(self.head_branch)
        if self.base_branch == self.head_branch:
            raise ValueError("base_branch and head_branch must differ")
        if not _CHANGE_HASH_RE.match(self.change_hash):
            raise ValueError("change_hash must be 8-64 lowercase hex characters")
        return self


class DistributionPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    owner_uid: str = Field(min_length=1)
    targets: tuple[ChangesetTarget, ...] = Field(min_length=1, max_length=MAX_BATCH_TARGETS)
    state: PlanState = PlanState.DRAFT
    rate_limit_per_host: int = Field(default=10, ge=1, le=MAX_RATE_LIMIT_PER_HOST)
    created_at: datetime
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_plan(self) -> DistributionPlan:
        require_aware(self.created_at)
        require_aware(self.updated_at)
        if self.updated_at < self.created_at:
            raise ValueError("updated_at must not precede created_at")
        keys = [(t.repo, t.base_branch, t.head_branch) for t in self.targets]
        if len(set(keys)) != len(keys):
            raise ValueError("plan targets must be unique per repo/branch pair")
        return self

    def transition(self, to: PlanState | str, now: datetime) -> DistributionPlan:
        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")
        target = _validate_edge(self.state, to, PLAN_TRANSITIONS)
        return self.model_copy(update={"state": PlanState(target), "updated_at": now})


class Changeset(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    changeset_id: str = Field(min_length=1)
    plan_id: str = Field(min_length=1)
    repo: str
    base_branch: str
    head_branch: str
    commit_sha: str | None = None
    pr_url: str | None = None
    state: ChangesetState = ChangesetState.PENDING
    attempts: int = Field(default=0, ge=0)
    error: str | None = None
    updated_at: datetime

    @model_validator(mode="after")
    def _validate_changeset(self) -> Changeset:
        require_aware(self.updated_at)
        validate_repo(self.repo)
        validate_branch(self.base_branch)
        validate_branch(self.head_branch)
        return self

    def transition(
        self,
        to: ChangesetState | str,
        now: datetime,
        *,
        commit_sha: str | None = None,
        pr_url: str | None = None,
        error: str | None = None,
    ) -> Changeset:
        require_aware(now)
        if now < self.updated_at:
            raise ValidationError("now must not move backwards from updated_at")
        target = _validate_edge(self.state, to, CHANGESET_TRANSITIONS)
        attempts = self.attempts
        if target == ChangesetState.EXECUTING.value:
            if self.attempts >= MAX_CHANGESET_ATTEMPTS:
                raise InvalidTransition(
                    self.state, target, "changeset retry budget exhausted"
                )
            attempts += 1
        if target == ChangesetState.OPEN.value and not (pr_url or commit_sha):
            raise ValidationError("open requires commit_sha or pr_url")
        if target == ChangesetState.FAILED.value and not error:
            raise ValidationError("failed requires error")
        return self.model_copy(
            update={
                "state": ChangesetState(target),
                "attempts": attempts,
                "commit_sha": commit_sha if commit_sha is not None else self.commit_sha,
                "pr_url": pr_url if pr_url is not None else self.pr_url,
                "error": error,
                "updated_at": now,
            }
        )


class BatchSpec(BaseModel):
    """Declarative batch change intent (``distribution.yaml``)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal["v1"] = "v1"
    repos: tuple[str, ...] = Field(min_length=1, max_length=MAX_BATCH_TARGETS)
    base_branch: str
    head_branch_template: str
    change_source: str
    draft: bool = True
    max_targets: int = Field(default=MAX_BATCH_TARGETS, ge=1, le=MAX_BATCH_TARGETS)
    rate_limit_per_host: int = Field(default=10, ge=1, le=MAX_RATE_LIMIT_PER_HOST)

    @model_validator(mode="after")
    def _validate_spec(self) -> BatchSpec:
        for repo in self.repos:
            validate_repo(repo)
        if len(set(self.repos)) != len(self.repos):
            raise ValueError("repos must not contain duplicates")
        if len(self.repos) > self.max_targets:
            raise ValueError("repos exceed max_targets")
        validate_branch(self.base_branch)
        _validate_branch_template(self.head_branch_template)
        if self.head_branch_template == self.base_branch:
            raise ValueError("head_branch_template must differ from base_branch")
        validate_change_source(self.change_source)
        return self


class PlanPreviewEntry(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    repo: str
    base_branch: str
    head_branch: str
    change_hash: str
    files_changed: int = Field(default=0, ge=0)
    insertions: int = Field(default=0, ge=0)
    deletions: int = Field(default=0, ge=0)
    conflict: bool = False
    pr_expected: bool = True
    error: str | None = None


class PlanPreview(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    plan_id: str
    generated_at: datetime
    expires_at: datetime
    entries: tuple[PlanPreviewEntry, ...]
    expected_prs: int = Field(default=0, ge=0)
    conflicts: int = Field(default=0, ge=0)
    errors: int = Field(default=0, ge=0)
    estimated_seconds: float = Field(default=0.0, ge=0.0)

    def expired(self, now: datetime) -> bool:
        require_aware(now)
        return now >= self.expires_at


class ChangesetRepo(Protocol):
    async def save_plan(self, plan: DistributionPlan) -> None: ...

    async def get_plan(self, plan_id: str) -> DistributionPlan | None: ...

    async def plans_by_task(self, task_id: str) -> list[DistributionPlan]: ...

    async def save_changeset(self, cs: Changeset) -> None: ...

    async def changesets(self, plan_id: str) -> list[Changeset]: ...

    async def by_state(self, state: ChangesetState) -> list[Changeset]: ...

    async def get_changeset(self, changeset_id: str) -> Changeset | None: ...


def select_git_credential(
    credentials: list[Credential], repo: str, now: datetime
) -> Credential | None:
    """Pick the least-recent active git credential whose scope covers ``repo``.

    Scopes must declare an explicit ``repo`` pattern or ``repos`` patterns;
    an empty scope never matches (default deny).
    """

    candidates: list[Credential] = []
    for credential in credentials:
        if credential.purpose != CredentialPurpose.GIT_PUSH:
            continue
        if credential.status != "active":
            continue
        if credential.expires_at is not None and credential.expires_at <= now:
            continue
        if _scope_matches(credential.scope, repo):
            candidates.append(credential)
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item.created_at, item.id))
    return candidates[0]


def _scope_matches(scope: dict[str, Any], repo: str) -> bool:
    single = scope.get("repo")
    patterns: list[str] = []
    if isinstance(single, str):
        patterns.append(single)
    many = scope.get("repos")
    if isinstance(many, (list, tuple)):
        patterns.extend(item for item in many if isinstance(item, str))
    return any(fnmatch.fnmatchcase(repo, pattern) for pattern in patterns)


def build_targets(
    *, task_id: str, spec: BatchSpec, title: str | None = None
) -> tuple[ChangesetTarget, ...]:
    change_hash = change_hash_for(task_id, spec.change_source)
    return tuple(
        ChangesetTarget(
            repo=repo,
            base_branch=spec.base_branch,
            head_branch=render_head_branch(
                spec.head_branch_template,
                repo=repo,
                task_id=task_id,
                change_hash=change_hash,
            ),
            change_hash=change_hash,
            draft=spec.draft,
            title=title,
        )
        for repo in spec.repos
    )


__all__ = [
    "CHANGESET_TRANSITIONS",
    "MAX_BATCH_TARGETS",
    "MAX_CHANGESET_ATTEMPTS",
    "PLAN_TRANSITIONS",
    "SUCCESS_STATES",
    "TERMINAL_CHANGESET_STATES",
    "BatchSpec",
    "Changeset",
    "ChangesetRepo",
    "ChangesetState",
    "ChangesetTarget",
    "DistributionPlan",
    "PlanPreview",
    "PlanPreviewEntry",
    "PlanState",
    "build_targets",
    "change_hash_for",
    "changeset_id_for",
    "plan_id_for",
    "render_head_branch",
    "select_git_credential",
    "validate_change_source",
]