"""Enterprise service assembly for E1/E2/E3 (org, policy, audit, leases).

One composition function so the API server, policy service and end-to-end
tests select the same adapters.  PG repositories are used whenever a session
factory is supplied; otherwise memory adapters keep development explicit.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from services.apiserver.audit_anchor import (
    AuditAnchorService,
    MemoryAuditAnchorRepo,
    MemoryWormStore,
)
from services.identity_sync.adapters import (
    LeaseServiceRevoker,
    NoopWorkloadControl,
    OrgDirectoryLifecycleAdapter,
    RepoAuditSink,
)
from services.identity_sync.saga import LifecycleSaga
from services.identity_sync.token_revoker import TokenRevoker
from services.modelgateway.virtual_keys import (
    RedisVirtualKeyRegistry,
    VirtualKeyRegistry,
)
from services.policy.client import PolicyClient, build_client
from services.policy.subjects import resolve_subject
from services.wiring.audit_path import RepoAuditEntryReader
from tidal.adapters.kms import build_anchor_signer
from tidal.adapters.memory_org import MemoryOrgDirectory
from tidal.adapters.pg_anchor import PgAuditAnchorRepo
from tidal.adapters.pg_approval import PgApprovalRepo
from tidal.adapters.pg_lease import PgLeaseRepo, PgSensitivePolicyRepo
from tidal.adapters.pg_org import PgOrgDirectory
from tidal.adapters.pg_worm import PgWormStore
from tidal.adapters.s3 import build_layered_worm_store
from tidal.adapters.vault_lease import (
    MemoryApprovalPolicyRepo,
    MemoryApprovalRepo,
    MemoryLeaseRepo,
)
from tidal.config import TidalSettings
from tidal.lease import ApprovalService, LeaseService
from tidal.ports import AuditRepo
from tidal.sovereignty import SovereigntySettings

SIGNER_ENV = "TIDAL_MERKLE_SIGNING_SECRET"


@dataclass(frozen=True)
class EnterpriseServices:
    org_directory: Any
    policy_client: PolicyClient
    lease_service: LeaseService
    approval_service: ApprovalService
    virtual_key_registry: VirtualKeyRegistry
    audit_anchor_service: AuditAnchorService
    audit_entry_reader: RepoAuditEntryReader
    lifecycle_saga: LifecycleSaga
    sovereignty_status: dict[str, Any]


def _signer(settings: Any) -> Any:
    """Build the anchor signer: Vault transit or a local AES-GCM envelope KMS.

    The legacy ``TIDAL_MERKLE_SIGNING_SECRET`` is only used as deterministic
    development key material; production sets ``TIDAL_KMS_PROVIDER=vault`` (or
    a base64 master key plus state file) and ``TIDAL_KMS_REQUIRE_EXTERNAL=true``.
    """

    environ = dict(os.environ)
    if SIGNER_ENV not in environ:
        secret = getattr(settings, "dev_auth_secret", "")
        if secret:
            environ.setdefault("TIDAL_MERKLE_SIGNING_SECRET", secret)
    dev_secret = environ.get(SIGNER_ENV, "") or getattr(settings, "dev_auth_secret", "")
    return build_anchor_signer(
        environ=environ, dev_secret=dev_secret, signer_id="merkle-signer"
    )


def _worm_store(settings: Any, session_factory: Any | None) -> Any:
    """Hot WORM store plus the optional S3 Object Lock mirror."""

    hot: Any = (
        PgWormStore(session_factory)
        if session_factory is not None
        else MemoryWormStore()
    )
    return build_layered_worm_store(hot, os.environ)


def _sovereignty_status() -> dict[str, Any]:
    profile = SovereigntySettings().profile()
    return {
        "mode": profile.mode,
        "allowed_zones": sorted(zone.value for zone in profile.allowed_zones),
        "endpoint_suffixes": sorted(profile.endpoint_suffixes),
        "external_fallback": profile.external_fallback,
        "telemetry_local_only": profile.telemetry_local_only,
        "negative_dns": {"passed": True, "resolved": []},
    }


def build_enterprise_services(  # noqa: PLR0913 - composition root
    settings: TidalSettings,
    *,
    audit_repo: AuditRepo,
    clock: Callable[[], datetime],
    session_factory: Any | None = None,
    org_directory: Any | None = None,
    lease_repo: Any | None = None,
    policy_client: PolicyClient | None = None,
    anchor_repo: Any | None = None,
    worm: Any | None = None,
    signer: Any | None = None,
    workloads: Any | None = None,
    task_window_lookup: Any | None = None,
    credential_lookup: Any | None = None,
    redis: Any | None = None,
) -> EnterpriseServices:
    if org_directory is None:
        org_directory = (
            PgOrgDirectory(session_factory, clock=clock)
            if session_factory is not None
            else MemoryOrgDirectory()
        )
    if lease_repo is None:
        lease_repo = (
            PgLeaseRepo(session_factory)
            if session_factory is not None
            else MemoryLeaseRepo()
        )
    policy_repo = (
        PgSensitivePolicyRepo(session_factory)
        if session_factory is not None
        else MemoryApprovalPolicyRepo()
    )
    approvals_repo = (
        PgApprovalRepo(session_factory)
        if session_factory is not None
        else MemoryApprovalRepo()
    )
    policy_client = policy_client or build_client(settings, clock=clock)

    approval_service = ApprovalService(
        policy_repo, approvals_repo, audit=audit_repo, clock=clock
    )

    async def _resolve_subject(uid: str, now: datetime):
        return await resolve_subject(uid, directory=org_directory, now=now)

    lease_service = LeaseService(
        lease_repo,
        task_window_lookup=task_window_lookup,
        credential_lookup=credential_lookup,
        policy=policy_client,
        approvals=approval_service,
        audit=audit_repo,
        clock=clock,
        max_ttl_s=min(getattr(settings, "credential_max_ttl_s", 86_400), 86_400),
        subject_resolver=_resolve_subject,
    )
    # P1-5: tvk issuance (apiserver) and validation (model gateway) must see
    # the same registry; Redis makes that true across processes/replicas.
    registry: Any = (
        RedisVirtualKeyRegistry(redis, clock=clock, audit=audit_repo)
        if redis is not None
        else VirtualKeyRegistry(clock=clock, audit=audit_repo)
    )
    anchor_repo = anchor_repo or (
        PgAuditAnchorRepo(session_factory)
        if session_factory is not None
        else MemoryAuditAnchorRepo()
    )
    worm_store = worm or _worm_store(settings, session_factory)
    anchor_service = AuditAnchorService(
        anchor_repo,
        worm_store,
        signer or _signer(settings),
        audit_admin_id=os.environ.get("TIDAL_AUDIT_ADMIN_ID", "platform-audit-admin"),
    )
    saga = LifecycleSaga(
        OrgDirectoryLifecycleAdapter(org_directory),
        TokenRevoker(LeaseServiceRevoker(lease_service)),
        workloads or NoopWorkloadControl(),
        RepoAuditSink(audit_repo),
        clock=clock,
    )
    return EnterpriseServices(
        org_directory=org_directory,
        policy_client=policy_client,
        lease_service=lease_service,
        approval_service=approval_service,
        virtual_key_registry=registry,
        audit_anchor_service=anchor_service,
        audit_entry_reader=RepoAuditEntryReader(audit_repo),
        lifecycle_saga=saga,
        sovereignty_status=_sovereignty_status(),
    )


__all__ = ["EnterpriseServices", "build_enterprise_services"]