"""E2 acceptance: negative sovereignty paths are impossible to bypass."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime

import pytest

from services.apiserver.audit_anchor import (
    AuditAnchorService,
    HmacAnchorSigner,
    MemoryAuditAnchorRepo,
    MemoryWormStore,
)
from services.modelgateway.schemas import EndpointConfig, EndpointSet
from services.modelgateway.sovereignty_check import guard_startup
from services.runner.renders.egress import (
    EgressConfig,
    EgressDestination,
    evaluate_egress,
    five_layer_controls,
    render_egress_policies,
)
from tidal.audit import entry_with_hash
from tidal.models import GENESIS_HASH, AuditEntry
from tidal.sovereignty import (
    DataClass,
    DataLevel,
    SovereigntyError,
    Zone,
    check_flow,
    default_profile,
)


@dataclass(frozen=True)
class Subject:
    clearance: DataLevel = DataLevel.L4
    bu: str = "bu-auto"
    projects: frozenset[str] = frozenset()
    status: str = "active"
    zone: Zone = Zone.Z3


def test_sovereignty_workflow_negative_paths() -> None:
    profile = default_profile("airgap_a")
    assert profile.external_fallback is False

    # External model endpoints never start.
    with pytest.raises(SovereigntyError):
        guard_startup(
            endpoint_set=EndpointSet(
                endpoints=(
                    EndpointConfig(
                        name="leak",
                        base_url="https://api.openai.com/v1",
                        models=("gpt",),
                    ),
                )
            ),
            profile=profile,
            environ={
                "HF_HUB_OFFLINE": "1",
                "TRANSFORMERS_OFFLINE": "1",
                "DO_NOT_TRACK": "1",
                "ANONYMIZED_TELEMETRY": "False",
            },
            resolver=lambda _host: (),
        )

    # No cross-domain flow, no metadata access, no external egress.
    l4 = DataClass(level=DataLevel.L4, zone=Zone.Z3, owner_bu="bu-auto")
    assert check_flow(l4, Zone.Z2, Subject()).allowed is False

    config = EgressConfig(
        mode="airgap_a",
        bu="bu-auto",
        tenant_id="tenant-1",
        namespace="tidal-dept-battery",
    )
    for destination in (
        EgressDestination(host="169.254.169.254", ip="169.254.169.254"),
        EgressDestination(host="93.184.216.34", ip="93.184.216.34", port=443),
        EgressDestination(host="10.0.0.5", ip="10.0.0.5", port=10250),
    ):
        allowed, _reason = evaluate_egress(config, destination)
        assert allowed is False
    assert len(render_egress_policies(config)) >= 3
    assert len(five_layer_controls(config)) == 5


async def test_audit_tamper_is_detected_and_located() -> None:
    repo = MemoryAuditAnchorRepo()
    worm = MemoryWormStore()
    signer = HmacAnchorSigner(
        b"e2e-merkle-signing-key-0123456789", key_ref="kms://k", signer_id="signer"
    )
    service = AuditAnchorService(repo, worm, signer, audit_admin_id="auditor")
    previous = GENESIS_HASH
    entries: list[AuditEntry] = []
    for index in range(6):
        raw = AuditEntry(
            entry_id=f"e-{index}",
            actor="u-1",
            action="tool.call",
            target="mcp:gitlab",
            payload={"index": index},
            ts=datetime(2026, 11, 20, 8, index, tzinfo=UTC),
        )
        entry = entry_with_hash(raw, previous)
        previous = entry.hash
        entries.append(entry)
    anchor = await service.anchor_day(
        tuple(entries), date(2026, 11, 20), now=datetime(2026, 11, 20, 12, tzinfo=UTC)
    )
    entries[3] = entries[3].model_copy(update={"payload": {"index": "forged"}})
    result = await service.verify_entries(tuple(entries), anchor)
    assert result.valid is False
    assert result.tampered_entry_id == "e-3"
    assert worm.records(), "anchor evidence must be in WORM storage"
    from services.apiserver.audit_anchor import WormViolation

    key = next(iter(worm.records()))
    with pytest.raises(WormViolation):
        await worm.delete(key)