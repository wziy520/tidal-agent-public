"""T-14: audit chain append, canonical hashing and role-filtered queries."""

from __future__ import annotations

from datetime import UTC, datetime

from services.apiserver.services.audit_service import AuditService
from services.apiserver.services.canonical import canonical_json, sha256_hex, utc_iso_millis
from tests.unit.apiserver.conftest import (
    code_dev_payload,
    seed_tenant,
)
from tidal.audit import compute_audit_hash
from tidal.models import GENESIS_HASH


async def test_chain_links_and_recomputes(bundle):
    service = AuditService(bundle)
    await service.append(
        tenant_id="t1",
        actor="u1",
        action="task.submitted",
        resource_type="task",
        resource_id="task-1",
        payload={"k": "v"},
        request_id="req-1",
    )
    await service.append(
        tenant_id="t1",
        actor="u1",
        action="task.cancelled",
        resource_type="task",
        resource_id="task-1",
        payload={"k": "v2"},
        request_id="req-2",
    )
    entries, total = await bundle.audits.query(None, 1, 10)
    assert total == 2
    chronological = list(reversed(entries))
    assert chronological[0].prev_hash == GENESIS_HASH
    previous = GENESIS_HASH
    for entry in chronological:
        assert entry.prev_hash == previous
        assert entry.hash == compute_audit_hash(previous, entry)
        previous = entry.hash
    assert chronological[0].payload["seq"] == 1
    assert chronological[1].payload["seq"] == 2
    assert chronological[0].payload["request_id"] == "req-1"
    assert chronological[0].target == "task:task-1"


def test_canonical_json_is_reproducible():
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})
    assert canonical_json({"x": 1.0}) == '{"x":"1.000000"}'
    assert canonical_json({"x": True}) == '{"x":true}'
    moment = datetime(2026, 11, 20, 13, 0, 0, 123456, tzinfo=UTC)
    assert utc_iso_millis(moment) == "2026-11-20T13:00:00.123Z"
    assert sha256_hex({"a": 1}) == sha256_hex({"a": 1})


async def test_query_filters_and_pagination(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("u1", "t1")
    )
    await client.post(
        "/api/v1/tasks", json=code_dev_payload(title="second"), headers=auth("u1", "t1")
    )
    headers = auth("u1", "t1")
    filtered = await client.get(
        "/api/v1/audit?action=task.submitted&limit=1", headers=headers
    )
    body = filtered.json()
    assert body["meta"]["total"] == 2
    assert len(body["data"]) == 1
    assert body["data"][0]["action"] == "task.submitted"
    second_page = await client.get(
        "/api/v1/audit?action=task.submitted&limit=1&page=2", headers=headers
    )
    assert len(second_page.json()["data"]) == 1
    assert (
        second_page.json()["data"][0]["seq"] != body["data"][0]["seq"]
    )


async def test_employee_only_sees_own_audit(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await seed_tenant(bundle, "t1", "u2")
    await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("u1", "t1")
    )
    await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("u2", "t1")
    )
    response = await client.get("/api/v1/audit", headers=auth("u1", "t1"))
    actors = {row["actor"] for row in response.json()["data"]}
    assert actors == {"u1"}


async def test_audit_has_no_mutation_routes(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    headers = auth("u1", "t1")
    delete = await client.delete("/api/v1/audit", headers=headers)
    put = await client.put("/api/v1/audit", headers=headers)
    assert delete.status_code == 405
    assert put.status_code == 405
    assert not hasattr(bundle.audits, "delete")
    assert not hasattr(bundle.audits, "update")

async def test_naive_time_filter_is_normalised(client, bundle, auth):
    await seed_tenant(bundle, "t1", "u1")
    await client.post(
        "/api/v1/tasks", json=code_dev_payload(), headers=auth("u1", "t1")
    )
    response = await client.get(
        "/api/v1/audit?from=2026-11-20T12:00:00", headers=auth("u1", "t1")
    )
    assert response.status_code == 200
    assert response.json()["meta"]["total"] >= 1


async def test_concurrent_appends_have_contiguous_seq(bundle):
    import asyncio

    service = AuditService(bundle)

    async def append_one(index: int) -> None:
        await service.append(
            tenant_id="t1",
            actor=f"u{index}",
            action="task.submitted",
            resource_type="task",
            resource_id=f"t{index}",
            payload={},
        )

    await asyncio.gather(*[append_one(index) for index in range(20)])
    entries, total = await bundle.audits.query(None, 1, 50)
    seqs = sorted(entry.payload["seq"] for entry in entries)
    assert total == 20
    assert seqs == list(range(1, 21))
    assert (await service.verify(tenant_id=None)).valid is True
