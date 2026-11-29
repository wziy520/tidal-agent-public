"""E2-T1: L1-L4 classification, cross-zone flow matrix and endpoint whitelist."""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from pydantic import ValidationError

from tidal.sovereignty import (
    DataClass,
    DataLevel,
    ExportControl,
    SovereigntyProfile,
    SovereigntySettings,
    Zone,
    check_flow,
    default_profile,
    endpoint_allowed,
    map_rnd_level,
    retention_days_for,
)


@dataclass(frozen=True)
class Subject:
    uid: str = "u-1"
    bu: str = "bu-auto"
    clearance: DataLevel = DataLevel.L3
    projects: frozenset[str] = frozenset({"p-battery"})
    status: str = "active"
    export_license_ids: frozenset[str] = frozenset()
    zone: Zone = Zone.Z2


def data_class(level: DataLevel, zone: Zone, **overrides) -> DataClass:
    values = {"level": level, "zone": zone, "owner_bu": "bu-auto"}
    values.update(overrides)
    return DataClass(**values)


def flow(src: DataClass, dst: Zone, subject: Subject | None = None):
    return check_flow(src, dst, subject or Subject())


# ---------------------------------------------------------------------------
# Negative-first: illegal combinations must be rejected at the boundary.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("level", "zone"),
    [
        (DataLevel.L3, Zone.Z1),
        (DataLevel.L3, Zone.Z0),
        (DataLevel.L4, Zone.Z2),
        (DataLevel.L4, Zone.Z4),
        (DataLevel.L2, Zone.Z0),
    ],
)
def test_level_zone_illegal_combination_rejected(level: DataLevel, zone: Zone) -> None:
    with pytest.raises(ValidationError):
        data_class(level, zone)


@pytest.mark.parametrize(
    ("level", "zone"),
    [
        (DataLevel.L1, Zone.Z0),
        (DataLevel.L1, Zone.Z4),
        (DataLevel.L2, Zone.Z1),
        (DataLevel.L2, Zone.Z2),
        (DataLevel.L3, Zone.Z2),
        (DataLevel.L4, Zone.Z3),
    ],
)
def test_level_zone_legal_combination_accepted(level: DataLevel, zone: Zone) -> None:
    assert data_class(level, zone).level is level


def test_export_controlled_public_data_rejected() -> None:
    with pytest.raises(ValidationError):
        data_class(DataLevel.L2, Zone.Z2, export_controlled=True)
    with pytest.raises(ValidationError):
        data_class(DataLevel.L1, Zone.Z1, export_controlled=True)


def test_export_controlled_l4_requires_license_metadata() -> None:
    with pytest.raises(ValidationError):
        ExportControl(controlled=True)
    control = ExportControl(controlled=True, eccn="3A001")
    assert control.controlled is True


def test_default_retention_by_level() -> None:
    assert retention_days_for(DataLevel.L1) == 30
    assert retention_days_for(DataLevel.L2) == 90
    assert retention_days_for(DataLevel.L3) == 180
    assert retention_days_for(DataLevel.L4) == 1095
    assert data_class(DataLevel.L3, Zone.Z2).retention_days == 180


def test_classification_is_frozen() -> None:
    item = data_class(DataLevel.L2, Zone.Z2)
    with pytest.raises(ValidationError):
        item.zone = Zone.Z1  # type: ignore[misc]


def test_rnd_level_mapping_is_one_way_and_complete() -> None:
    assert map_rnd_level("L0") is DataLevel.L1
    assert map_rnd_level("L1") is DataLevel.L2
    assert map_rnd_level("L2") is DataLevel.L3
    assert map_rnd_level("L3") is DataLevel.L4
    with pytest.raises(ValueError):
        map_rnd_level("L9")


# ---------------------------------------------------------------------------
# Cross-zone matrix: deny by default, approvals are not "allowed".
# ---------------------------------------------------------------------------


def test_same_zone_cleared_read_allowed() -> None:
    decision = flow(data_class(DataLevel.L3, Zone.Z2), Zone.Z2)
    assert decision.allowed is True
    assert decision.required_approvals == ()


def test_low_clearance_cannot_access_high_level() -> None:
    decision = flow(
        data_class(DataLevel.L3, Zone.Z2),
        Zone.Z2,
        Subject(clearance=DataLevel.L2),
    )
    assert decision.allowed is False
    assert decision.hard_deny is True
    assert decision.reason == "clearance_insufficient"


def test_inactive_subject_denied_even_with_clearance() -> None:
    decision = flow(
        data_class(DataLevel.L2, Zone.Z2),
        Zone.Z2,
        Subject(status="terminated"),
    )
    assert decision.allowed is False
    assert decision.reason == "subject_inactive"


@pytest.mark.parametrize("dst", [Zone.Z0, Zone.Z1, Zone.Z4])
def test_l4_never_leaves_secure_zone(dst: Zone) -> None:
    decision = flow(
        data_class(DataLevel.L4, Zone.Z3),
        dst,
        Subject(clearance=DataLevel.L4, zone=Zone.Z3),
    )
    assert decision.allowed is False
    assert decision.hard_deny is True
    assert decision.reason == "l4_cross_domain_denied"


def test_cross_bu_sharing_requires_double_signature() -> None:
    decision = flow(
        data_class(DataLevel.L2, Zone.Z2),
        Zone.Z2,
        Subject(bu="bu-other"),
    )
    assert decision.allowed is False
    assert decision.reason == "cross_bu_approval_required"
    assert set(decision.required_approvals) == {"source_bu_owner", "security"}


def test_raw_l3_cannot_leave_research_zone_as_report() -> None:
    decision = flow(data_class(DataLevel.L3, Zone.Z2), Zone.Z1)
    assert decision.allowed is False
    assert decision.hard_deny is True
    assert decision.reason == "raw_data_cross_domain_denied"


def test_aggregated_l3_report_still_needs_owner_approval() -> None:
    decision = flow(
        data_class(DataLevel.L3, Zone.Z2, tags=frozenset({"aggregated"})),
        Zone.Z1,
    )
    assert decision.allowed is False
    assert decision.reason == "approval_required"
    assert decision.required_approvals == ("data_owner",)


def test_secure_zone_egress_requires_declassification() -> None:
    src = data_class(DataLevel.L4, Zone.Z3)
    subject = Subject(clearance=DataLevel.L4, zone=Zone.Z3)
    denied = flow(src, Zone.Z2, subject)
    assert denied.allowed is False
    assert denied.reason == "declassification_required"

    declassified = data_class(
        DataLevel.L4, Zone.Z3, tags=frozenset({"declassified"}), export_controlled=False
    )
    approved = flow(declassified, Zone.Z2, subject)
    assert approved.allowed is False
    assert approved.reason == "approval_required"
    assert set(approved.required_approvals) == {"data_owner", "security"}


def test_research_to_ot_requires_signed_release() -> None:
    denied = flow(data_class(DataLevel.L2, Zone.Z2), Zone.Z4)
    assert denied.allowed is False
    assert denied.reason == "signed_release_required"
    allowed = flow(
        data_class(DataLevel.L2, Zone.Z2, tags=frozenset({"signed_release"})),
        Zone.Z4,
    )
    assert allowed.allowed is True


def test_ot_to_research_only_aggregated_telemetry() -> None:
    denied = flow(data_class(DataLevel.L2, Zone.Z4), Zone.Z2)
    assert denied.allowed is False
    assert denied.hard_deny is True
    assert denied.reason == "raw_ot_data_denied"
    allowed = flow(
        data_class(DataLevel.L2, Zone.Z4, tags=frozenset({"aggregated_telemetry"})),
        Zone.Z2,
    )
    assert allowed.allowed is True


def test_public_ingress_to_office_is_proxy_only() -> None:
    decision = flow(data_class(DataLevel.L1, Zone.Z0), Zone.Z1)
    assert decision.allowed is True
    assert decision.reason == "proxy_only"


def test_office_to_public_public_data_allowed_but_internal_needs_approval() -> None:
    public = flow(data_class(DataLevel.L1, Zone.Z1), Zone.Z0)
    assert public.allowed is True
    internal = flow(data_class(DataLevel.L2, Zone.Z1), Zone.Z0)
    assert internal.allowed is False
    assert internal.reason == "approval_required"


def test_unknown_destination_zone_denied_not_crashed() -> None:
    decision = check_flow(data_class(DataLevel.L2, Zone.Z2), "Z9", Subject())
    assert decision.allowed is False
    assert decision.hard_deny is True
    assert decision.reason == "unknown_zone"


def test_export_controlled_without_license_is_hard_denied() -> None:
    src = data_class(DataLevel.L4, Zone.Z3, export_controlled=True)
    decision = flow(src, Zone.Z3, Subject(clearance=DataLevel.L4, zone=Zone.Z3))
    assert decision.allowed is False
    assert decision.hard_deny is True
    assert decision.reason == "export_control_denied"


def test_export_controlled_with_license_same_zone_allowed() -> None:
    src = data_class(DataLevel.L4, Zone.Z3, export_controlled=True)
    subject = Subject(
        clearance=DataLevel.L4,
        zone=Zone.Z3,
        export_license_ids=frozenset({"ECCN-3A001-42"}),
    )
    decision = flow(src, Zone.Z3, subject)
    assert decision.allowed is True


# ---------------------------------------------------------------------------
# Application-layer endpoint whitelist.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "https://api.openai.com/v1",
        "https://huggingface.co/models/x",
        "https://pypi.org/simple",
        "https://evilcorp.internal/v1",
        "https://api.corp.internal.evil.com/v1",
        "https://user:pass@llm.corp.internal/v1",
        "http://169.254.169.254/latest/meta-data",
        "https://10.0.0.5/v1",
    ],
)
def test_external_model_endpoints_rejected(url: str) -> None:
    assert endpoint_allowed(url, default_profile()) is False


@pytest.mark.parametrize(
    "url",
    [
        "https://llm.corp.internal/v1",
        "https://inference.corp.internal",
        "http://llm.corp.internal:8443/v1",
    ],
)
def test_internal_model_endpoints_allowed(url: str) -> None:
    assert endpoint_allowed(url, default_profile()) is True


def test_mock_endpoint_never_leaves_process() -> None:
    assert endpoint_allowed("mock://deepseek-local", default_profile()) is True


# ---------------------------------------------------------------------------
# Profile invariants: external fallback and telemetry egress can never be on.
# ---------------------------------------------------------------------------


def test_external_fallback_profile_rejected() -> None:
    with pytest.raises(ValidationError):
        SovereigntyProfile(
            mode="airgap_b",
            allowed_zones=frozenset({Zone.Z1, Zone.Z2}),
            endpoint_suffixes=frozenset({".corp.internal"}),
            external_fallback=True,
        )


def test_global_telemetry_profile_rejected() -> None:
    with pytest.raises(ValidationError):
        SovereigntyProfile(
            mode="airgap_b",
            allowed_zones=frozenset({Zone.Z1, Zone.Z2}),
            endpoint_suffixes=frozenset({".corp.internal"}),
            telemetry_local_only=False,
        )


def test_airgap_a_profile_cannot_include_public_zone() -> None:
    with pytest.raises(ValidationError):
        SovereigntyProfile(
            mode="airgap_a",
            allowed_zones=frozenset({Zone.Z0, Zone.Z3}),
            endpoint_suffixes=frozenset({".corp.internal"}),
        )


def test_suffixes_are_normalized() -> None:
    profile = SovereigntyProfile(
        mode="airgap_b",
        allowed_zones=frozenset({Zone.Z2}),
        endpoint_suffixes=frozenset({"corp.internal"}),
    )
    assert profile.endpoint_suffixes == frozenset({".corp.internal"})


def test_profile_defaults_by_mode() -> None:
    a = default_profile("airgap_a")
    b = default_profile("airgap_b")
    c = default_profile("airgap_c")
    assert a.allowed_zones == frozenset({Zone.Z3})
    assert Zone.Z0 not in b.allowed_zones
    assert Zone.Z0 in c.allowed_zones
    assert all(item.external_fallback is False for item in (a, b, c))


def test_settings_read_sovereignty_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIDAL_SOVEREIGNTY_PROFILE", "airgap_a")
    monkeypatch.setenv("TIDAL_MODEL_ENDPOINT_SUFFIXES", ".corp.internal,.svc.internal")
    monkeypatch.setenv("TIDAL_DNS_NEGATIVE_CHECK", "api.openai.com,pypi.org")
    settings = SovereigntySettings()
    assert settings.sovereignty_profile == "airgap_a"
    assert settings.suffixes() == (".corp.internal", ".svc.internal")
    assert settings.negative_dns_hosts() == ("api.openai.com", "pypi.org")
    assert settings.profile().mode == "airgap_a"