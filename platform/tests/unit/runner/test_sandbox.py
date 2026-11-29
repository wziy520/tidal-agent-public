"""T14-04: gVisor admission is enforced, never silently downgraded."""

from __future__ import annotations

import pytest

from services.runner.sandbox import (
    SandboxPreflight,
    SandboxUnavailable,
    classify_trust,
)


async def test_untrusted_without_runtimeclass_rejected(fake_k8s, sandbox) -> None:
    fake_k8s.runtimeclass_present = False
    with pytest.raises(SandboxUnavailable) as info:
        await sandbox.require_capacity("untrusted")
    assert info.value.reason == "gvisor_runtimeclass_missing"
    assert info.value.code == "sandbox_unavailable"


async def test_untrusted_without_nodes_rejected(fake_k8s, sandbox) -> None:
    fake_k8s.sandbox_nodes = 0
    with pytest.raises(SandboxUnavailable) as info:
        await sandbox.require_capacity("untrusted")
    assert info.value.reason == "no_gvisor_capacity"


async def test_trusted_readonly_allowed_without_gvisor(fake_k8s) -> None:
    fake_k8s.runtimeclass_present = False
    preflight = SandboxPreflight(fake_k8s)
    await preflight.require_capacity("trusted_readonly")


async def test_trusted_readonly_requires_agent_nodes(fake_k8s) -> None:
    fake_k8s.agent_nodes = 0
    preflight = SandboxPreflight(fake_k8s)
    with pytest.raises(SandboxUnavailable) as info:
        await preflight.require_capacity("trusted_readonly")
    assert info.value.reason == "no_agent_capacity"


async def test_invalid_trust_rejected(sandbox) -> None:
    with pytest.raises(ValueError):
        await sandbox.require_capacity("privileged")


def test_classify_trust__doc_template_declared_untrusted_forces_gvisor() -> None:
    from tidal.models import TaskType

    assert (
        classify_trust(TaskType.DOC, {"trust_level": "untrusted"})
        == "untrusted"
    )
    assert (
        classify_trust(TaskType.REVIEW, {}, trust_level="untrusted")
        == "untrusted"
    )
    # A template declaring trusted cannot override the always-untrusted types.
    assert (
        classify_trust(TaskType.CODE_DEV, {"trust_level": "trusted"})
        == "untrusted"
    )
    # Read-only doc/review stays runc-eligible only without a declaration.
    assert classify_trust(TaskType.DOC, {}) == "trusted_readonly"
    assert classify_trust(TaskType.DOC, {"trust_level": "trusted"}) == "trusted_readonly"


def test_classify_trust__unknown_declaration_fails_closed() -> None:
    from tidal.models import TaskType

    with pytest.raises(ValueError):
        classify_trust(TaskType.DOC, {"trust_level": "runc-please"})


async def test_untrusted_doc_without_gvisor_is_rejected(fake_k8s) -> None:
    from tidal.models import TaskType

    fake_k8s.runtimeclass_present = False
    preflight = SandboxPreflight(fake_k8s)
    assert classify_trust(TaskType.DOC, {"trust_level": "untrusted"}) == "untrusted"
    with pytest.raises(SandboxUnavailable) as info:
        await preflight.require_capacity(
            classify_trust(TaskType.DOC, {"trust_level": "untrusted"})
        )
    assert info.value.reason == "gvisor_runtimeclass_missing"