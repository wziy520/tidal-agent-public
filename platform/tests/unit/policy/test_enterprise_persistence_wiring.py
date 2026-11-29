"""Enterprise composition selects PG WORM/approvals whenever PG is present."""

from __future__ import annotations

from services.apiserver.audit_anchor import MemoryWormStore
from services.wiring.enterprise import build_enterprise_services
from tests.conftest import FIXED_NOW
from tidal.adapters.memory import MemoryAuditRepo
from tidal.adapters.pg_approval import PgApprovalRepo
from tidal.adapters.pg_worm import PgWormStore
from tidal.adapters.vault_lease import MemoryApprovalRepo
from tidal.config import TidalSettings


def _settings() -> TidalSettings:
    return TidalSettings(
        policy_mode="shadow",
        dev_auth_secret="enterprise-wiring-secret-0123456789",
    )


def test_production_session_factory_selects_durable_adapters() -> None:
    services = build_enterprise_services(
        _settings(),
        audit_repo=MemoryAuditRepo(),
        clock=lambda: FIXED_NOW,
        session_factory=object(),
    )
    assert isinstance(services.audit_anchor_service.worm, PgWormStore)
    assert isinstance(services.approval_service.repo, PgApprovalRepo)


def test_memory_mode_keeps_explicit_in_memory_adapters() -> None:
    services = build_enterprise_services(
        _settings(),
        audit_repo=MemoryAuditRepo(),
        clock=lambda: FIXED_NOW,
    )
    assert isinstance(services.audit_anchor_service.worm, MemoryWormStore)
    assert isinstance(services.approval_service.repo, MemoryApprovalRepo)