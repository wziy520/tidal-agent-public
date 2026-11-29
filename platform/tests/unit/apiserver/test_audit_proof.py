"""E2-T9: Merkle proof API, batch verify API, sovereignty status and audit-of-auditor."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from services.apiserver.audit_anchor import (
    AuditAnchorService,
    HmacAnchorSigner,
    MemoryAuditAnchorRepo,
    MemoryWormStore,
)
from services.apiserver.auth.deps import get_current_user, require_service
from services.apiserver.auth.jwt import Principal
from services.apiserver.error_mapping import install_exception_handlers
from services.apiserver.routers import audit_proof
from tidal.audit import entry_with_hash
from tidal.models import GENESIS_HASH, AuditEntry

NOW = datetime(2026, 11, 20, 23, 0, tzinfo=UTC)
DAY = date(2026, 11, 20)


def make_entries() -> tuple[AuditEntry, ...]:
    previous = GENESIS_HASH
    entries: list[AuditEntry] = []
    for index in range(5):
        raw = AuditEntry(
            entry_id=f"e-{index}",
            tenant_id="tenant-1",
            actor="u-1",
            action="task.submit",
            target=f"task:{index}",
            payload={"index": index},
            ts=datetime(2026, 11, 20, 10, index, tzinfo=UTC),
        )
        entry = entry_with_hash(raw, previous)
        previous = entry.hash
        entries.append(entry)
    return tuple(entries)


class EntryReader:
    def __init__(self, entries: tuple[AuditEntry, ...]) -> None:
        self.entries = entries

    async def get(self, entry_id: str) -> AuditEntry | None:
        return next((entry for entry in self.entries if entry.entry_id == entry_id), None)

    async def entries_for_day(self, day: date) -> tuple[AuditEntry, ...]:
        return tuple(entry for entry in self.entries if entry.ts.date() == day)


class AuditService:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.events: list[dict] = []

    async def append(self, **kwargs) -> str:
        if self.fail:
            raise RuntimeError("audit unavailable")
        self.events.append(kwargs)
        return "hash"


@pytest.fixture
async def anchor_service():
    repo = MemoryAuditAnchorRepo()
    worm = MemoryWormStore()
    signer = HmacAnchorSigner(
        b"unit-test-proof-signing-key-32-", key_ref="kms://k", signer_id="signer"
    )
    service = AuditAnchorService(
        repo, worm, signer, audit_admin_id="audit-admin"
    )
    entries = make_entries()
    anchor = await service.anchor_day(entries, DAY, now=NOW)
    return service, entries, anchor


def build_app(service, entries, audit_service: AuditService) -> FastAPI:
    app = FastAPI()
    install_exception_handlers(app)
    app.include_router(audit_proof.router, prefix="/api/v1")
    app.include_router(audit_proof.internal_router)
    app.state.audit_anchor_service = service
    app.state.audit_entry_reader = EntryReader(entries)
    app.state.audit_service = audit_service
    app.state.sovereignty_status = {
        "mode": "airgap_b",
        "allowed_zones": ["Z1", "Z2", "Z3"],
        "external_fallback": False,
        "telemetry_local_only": True,
        "endpoint_suffixes": [".corp.internal"],
        "negative_dns": {"passed": True, "resolved": []},
    }
    app.dependency_overrides[get_current_user] = lambda: Principal(
        uid="auditor-1", tenant_id="tenant-1", role="auditor"
    )
    app.dependency_overrides[require_service] = lambda: Principal(
        uid="svc", tenant_id="platform", role="platform-admin", service="svc"
    )
    return app


@pytest.fixture
async def client(anchor_service):
    service, entries, _ = anchor_service
    audit = AuditService()
    app = build_app(service, entries, audit)
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as http:
        yield http, audit, app


async def test_proof_api_returns_verified_proof_and_audits_access(client) -> None:
    http, audit, _app = client
    response = await http.get("/api/v1/audit/proof/e-2")
    assert response.status_code == 200
    payload = response.json()
    assert payload["success"] is True
    data = payload["data"]
    assert data["entry_id"] == "e-2"
    assert data["index"] == 2
    assert data["proof"]
    assert audit.events[-1]["action"] == "audit.proof_read"
    assert audit.events[-1]["resource_id"] == "e-2"


async def test_proof_api_unknown_entry_404(client) -> None:
    http, _audit, app = client
    response = await http.get("/api/v1/audit/proof/missing")
    assert response.status_code == 404
    assert response.json()["success"] is False


async def test_proof_api_fails_closed_when_audit_write_fails(anchor_service) -> None:
    service, entries, _ = anchor_service
    app = build_app(service, entries, AuditService(fail=True))
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as http:
        response = await http.get("/api/v1/audit/proof/e-1")
    assert response.status_code == 500


async def test_internal_verify_api(client) -> None:
    http, _audit, app = client
    entries = make_entries()
    anchor = await app.state.audit_anchor_service.repo.latest_anchor(DAY)
    response = await http.post(
        "/internal/v1/audit/verify",
        json={"hashes": [entry.hash for entry in entries], "root": anchor.root},
    )
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["valid"] is True
    assert data["count"] == 5


async def test_internal_verify_detects_tamper(client) -> None:
    http, _audit, app = client
    entries = make_entries()
    anchor = await app.state.audit_anchor_service.repo.latest_anchor(DAY)
    hashes = [entry.hash for entry in entries]
    hashes[2] = "ff" * 32
    response = await http.post(
        "/internal/v1/audit/verify",
        json={"hashes": hashes, "root": anchor.root},
    )
    assert response.status_code == 200
    assert response.json()["data"]["valid"] is False


async def test_sovereignty_status_and_data_classes(client) -> None:
    http, _audit, app = client
    status = await http.get("/api/v1/sovereignty/status")
    assert status.status_code == 200
    assert status.json()["data"]["mode"] == "airgap_b"

    classes = await http.get("/api/v1/data/classes")
    assert classes.status_code == 200
    items = classes.json()["data"]
    assert {item["level"] for item in items} == {"L1", "L2", "L3", "L4"}
    assert all(item["retention_days"] > 0 for item in items)