"""Strict parser for declarative batch-change specs (spec 10 section 5.3).

``distribution.yaml`` describes *which repositories* receive *which artifact
mapping rule*; it can never carry executable steps.  The parser only uses
``yaml.safe_load``, rejects unknown fields, enforces the repository allowlist
and caps the plan at :data:`MAX_BATCH_TARGETS` repositories.
"""

from __future__ import annotations

import fnmatch
from collections.abc import Iterable, Mapping
from typing import Any

import yaml
from pydantic import ValidationError as PydanticValidationError

from tidal.changeset import MAX_BATCH_TARGETS, BatchSpec
from tidal.errors import ValidationError

# Agents may only open merge-request branches under this prefix.  Without it a
# batch spec can target "main" (or any protected branch) directly.
HEAD_BRANCH_PREFIX = "tidal/"


def require_head_branch_prefix(template: str) -> str:
    if not isinstance(template, str) or not template.startswith(HEAD_BRANCH_PREFIX):
        raise _error(
            f"head_branch_template must start with {HEAD_BRANCH_PREFIX!r}"
        )
    return template


def _error(message: str) -> ValidationError:
    return ValidationError(message)


def parse_batch_spec(
    yaml_text: str,
    *,
    allowed_repos: Iterable[str] | None = None,
    max_targets: int = MAX_BATCH_TARGETS,
) -> BatchSpec:
    """Parse and validate ``distribution.yaml`` text.

    ``allowed_repos`` is an optional glob allowlist (for example
    ``("org/*",)``) derived from the owner's credential scopes.  When present,
    every requested repository must match at least one pattern.
    """

    if not isinstance(yaml_text, str) or not yaml_text.strip():
        raise _error("batch spec must be a non-empty YAML document")
    try:
        document = yaml.safe_load(yaml_text)
    except yaml.YAMLError as exc:
        raise _error("batch spec is not valid YAML") from exc
    if not isinstance(document, Mapping):
        raise _error("batch spec must be a YAML mapping")
    return parse_batch_spec_data(
        dict(document), allowed_repos=allowed_repos, max_targets=max_targets
    )


def parse_batch_spec_data(
    data: Mapping[str, Any],
    *,
    allowed_repos: Iterable[str] | None = None,
    max_targets: int = MAX_BATCH_TARGETS,
) -> BatchSpec:
    """Validate an already-decoded mapping (API JSON body path)."""

    if not isinstance(data, Mapping):
        raise _error("batch spec must be a mapping")
    if max_targets < 1:
        raise _error("max_targets configuration must be positive")
    try:
        spec = BatchSpec.model_validate(dict(data))
    except PydanticValidationError as exc:
        first = exc.errors()[0] if exc.errors() else {"msg": "invalid batch spec"}
        raise _error(f"invalid batch spec: {first.get('msg', 'invalid')}") from exc
    require_head_branch_prefix(spec.head_branch_template)
    if len(spec.repos) > max_targets:
        raise _error(
            f"batch spec requests {len(spec.repos)} repos, limit is {max_targets}"
        )
    if allowed_repos is not None:
        patterns = tuple(
            pattern.strip() for pattern in allowed_repos if pattern and pattern.strip()
        )
        for repo in spec.repos:
            if not any(fnmatch.fnmatchcase(repo, pattern) for pattern in patterns):
                raise _error(f"repository is not allowed by owner credentials: {repo}")
    return spec


def credential_repo_patterns(credentials: Iterable[Any]) -> tuple[str, ...]:
    """Collect repo glob patterns from active git credentials (allowlist input)."""

    patterns: list[str] = []
    for credential in credentials:
        purpose = getattr(getattr(credential, "purpose", None), "value", None)
        if purpose != "git_push":
            continue
        scope = getattr(credential, "scope", {}) or {}
        single = scope.get("repo")
        if isinstance(single, str):
            patterns.append(single)
        many = scope.get("repos")
        if isinstance(many, (list, tuple)):
            patterns.extend(item for item in many if isinstance(item, str))
    return tuple(dict.fromkeys(patterns))


__all__ = [
    "HEAD_BRANCH_PREFIX",
    "credential_repo_patterns",
    "parse_batch_spec",
    "parse_batch_spec_data",
    "require_head_branch_prefix",
]