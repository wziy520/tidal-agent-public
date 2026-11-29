"""T-15: hash-chain verification and precise tamper localisation."""

from __future__ import annotations

import time
import uuid

from services.apiserver.services.audit_service import AuditService
from tests.unit.apiserver.conftest import (
    code_dev_payload,
    seed_tenant,
)
from tidal.models import AuditEntry


async def _seed_chain(client, bundle, auth, count: int = 3):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    for index in range(count):
        await client.post(
            "/api/v1/tasks",
            json=code_dev_payload(title=f"task {index}"),
            headers=headers,
        )
    return headers


async def test_valid_chain(client, bundle, auth):
    headers = await _seed_chain(client, bundle, auth)
    admin = auth("root", "t1", role="platform-admin")
    response = await client.get("/api/v1/audit/verify", headers=admin)
    body = response.json()["data"]
    assert body["valid"] is True
    assert body["checked"] == 3
    assert body["first_break_seq"] is None
    entries, _ = await bundle.audits.query(None, 1, 10)
    assert body["head_hash"] == entries[0].hash
    assert headers


async def test_tampered_payload_detected(client, bundle, auth):
    await _seed_chain(client, bundle, auth)
    entries = bundle.audits._entries
    entries[1] = entries[1].model_copy(
        update={"payload": {**entries[1].payload, "actor": "evil"}}
    )
    response = await client.get(
        "/api/v1/audit/verify", headers=auth("root", "t1", role="platform-admin")
    )
    body = response.json()["data"]
    assert body["valid"] is False
    assert body["first_break_seq"] == 2


async def test_tampered_hash_detected(client, bundle, auth):
    await _seed_chain(client, bundle, auth)
    entries = bundle.audits._entries
    entries[2] = entries[2].model_copy(update={"hash": "f" * 64})
    body = (
        await client.get(
            "/api/v1/audit/verify",
            headers=auth("root", "t1", role="platform-admin"),
        )
    ).json()["data"]
    assert body["valid"] is False
    assert body["first_break_seq"] == 3


async def test_tampered_prev_hash_detected(client, bundle, auth):
    await _seed_chain(client, bundle, auth)
    entries = bundle.audits._entries
    entries[0] = entries[0].model_copy(update={"prev_hash": "a" * 64})
    body = (
        await client.get(
            "/api/v1/audit/verify",
            headers=auth("root", "t1", role="platform-admin"),
        )
    ).json()["data"]
    assert body["valid"] is False
    assert body["first_break_seq"] == 1


async def test_deleted_entry_detected(client, bundle, auth):
    await _seed_chain(client, bundle, auth)
    del bundle.audits._entries[1]
    body = (
        await client.get(
            "/api/v1/audit/verify",
            headers=auth("root", "t1", role="platform-admin"),
        )
    ).json()["data"]
    assert body["valid"] is False
    assert body["first_break_seq"] == 2


async def test_range_verification(client, bundle, auth):
    await _seed_chain(client, bundle, auth)
    response = await client.get(
        "/api/v1/audit/verify?from_seq=2&to_seq=2",
        headers=auth("root", "t1", role="platform-admin"),
    )
    body = response.json()["data"]
    assert body["valid"] is True
    assert body["checked"] == 1
    invalid_range = await client.get(
        "/api/v1/audit/verify?from_seq=5&to_seq=2",
        headers=auth("root", "t1", role="platform-admin"),
    )
    assert invalid_range.json()["data"]["valid"] is False


async def test_employee_cannot_verify(client, bundle, auth):
    await _seed_chain(client, bundle, auth, count=1)
    response = await client.get("/api/v1/audit/verify", headers=auth("u1", "t1"))
    assert response.status_code == 403


async def test_1000_entry_chain_verifies_fast(bundle):
    now = bundle.clock()
    for index in range(1000):
        await bundle.audits.append(
            AuditEntry(
                entry_id=uuid.uuid4().hex,
                tenant_id="t1",
                actor="system",
                action="bulk",
                target="bulk",
                payload={"seq": index + 1},
                ts=now,
            )
        )
    service = AuditService(bundle)
    started = time.perf_counter()
    result = await service.verify(tenant_id=None)
    elapsed = time.perf_counter() - started
    assert result.valid is True
    assert result.checked == 1000
    assert elapsed < 1.0