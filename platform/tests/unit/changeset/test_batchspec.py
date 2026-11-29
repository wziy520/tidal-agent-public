"""Batch spec YAML parser (E4-T1): strict schema, allowlists, no scripts."""

from __future__ import annotations

import pytest

from services.distributor.batchspec import (
    credential_repo_patterns,
    parse_batch_spec,
    parse_batch_spec_data,
)
from tidal.errors import TidalError, ValidationError

VALID = """
version: v1
repos:
  - org/a
  - org/b
base_branch: main
head_branch_template: "tidal/{task_id}/{repo_name}"
change_source: artifact:patch.diff
draft: true
max_targets: 500
rate_limit_per_host: 10
"""


def test_parses_valid_spec() -> None:
    spec = parse_batch_spec(VALID)
    assert spec.repos == ("org/a", "org/b")
    assert spec.draft is True
    assert spec.rate_limit_per_host == 10


def test_rejects_empty_or_non_mapping_yaml() -> None:
    for text in ("", "   ", "- a\n- b", "42", "repos: [org/a]"):
        with pytest.raises(ValidationError):
            parse_batch_spec(text)


def test_rejects_malformed_yaml() -> None:
    with pytest.raises(ValidationError):
        parse_batch_spec("repos: [unclosed\nbase_branch: main")


def test_rejects_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        parse_batch_spec(VALID + "\nbackdoor: true\n")


def test_enforces_repo_allowlist() -> None:
    spec = parse_batch_spec(VALID, allowed_repos=("org/*",))
    assert len(spec.repos) == 2
    with pytest.raises(ValidationError):
        parse_batch_spec(VALID, allowed_repos=("other/*",))
    with pytest.raises(ValidationError):
        parse_batch_spec(VALID, allowed_repos=("org/a",))


def test_enforces_configured_max_targets() -> None:
    with pytest.raises(ValidationError):
        parse_batch_spec(VALID, max_targets=1)


def test_rejects_scripts_and_traversal_in_change_source() -> None:
    for source in (
        "script:rm -rf /",
        "artifact:../../etc/passwd",
        "artifact:patch.diff; rm -rf /",
        "bash -c whoami",
        "artifact:ok\nrm -rf /",
    ):
        text = VALID.replace("artifact:patch.diff", source)
        with pytest.raises((ValidationError, TidalError)):
            parse_batch_spec(text)


def test_rejects_unsafe_branches() -> None:
    for branch in ("-evil", "a..b", "bad branch", "tidal/{unknown}"):
        text = VALID.replace('"tidal/{task_id}/{repo_name}"', f'"{branch}"')
        with pytest.raises((ValidationError, TidalError)):
            parse_batch_spec(text)


def test_rejects_more_than_500_repos_even_if_yaml_allows() -> None:
    repos = "\n".join(f"  - org/repo{i}" for i in range(501))
    text = VALID.replace("  - org/a\n  - org/b", repos).replace(
        "max_targets: 500", "max_targets: 500"
    )
    with pytest.raises((ValidationError, TidalError)):
        parse_batch_spec(text)


def test_does_not_accept_python_objects() -> None:
    with pytest.raises(ValidationError):
        parse_batch_spec("!!python/object/apply:os.system ['touch /tmp/pwned']")

def test_parse_data_rejects_non_mapping_and_bad_limit() -> None:
    with pytest.raises(ValidationError):
        parse_batch_spec_data(None)  # type: ignore[arg-type]
    with pytest.raises(ValidationError):
        parse_batch_spec_data({"repos": ["org/a"]}, max_targets=0)


def test_credential_repo_patterns_collects_git_push_scopes() -> None:
    from types import SimpleNamespace

    from tidal.distribution import CredentialPurpose

    credentials = [
        SimpleNamespace(
            purpose=CredentialPurpose.GIT_PUSH,
            scope={"repo": "org/a", "repos": ["org/*", "team-*/*"]},
        ),
        SimpleNamespace(
            purpose=CredentialPurpose.WEBHOOK,
            scope={"repo": "hooks.example.com"},
        ),
        SimpleNamespace(purpose=CredentialPurpose.GIT_PUSH, scope={}),
    ]
    assert credential_repo_patterns(credentials) == (
        "org/a",
        "org/*",
        "team-*/*",
    )


def test_allowlist_can_be_derived_from_credentials() -> None:
    from types import SimpleNamespace

    from tidal.distribution import CredentialPurpose

    patterns = credential_repo_patterns(
        [
            SimpleNamespace(
                purpose=CredentialPurpose.GIT_PUSH, scope={"repos": ["org/*"]}
            )
        ]
    )
    spec = parse_batch_spec(VALID, allowed_repos=patterns)
    assert spec.repos == ("org/a", "org/b")
