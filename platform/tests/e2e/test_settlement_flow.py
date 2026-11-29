"""E2E chargeback settlement: generate -> confirm -> settle with audit (D-016)."""

from __future__ import annotations

from decimal import Decimal

from tests.e2e.conftest import (
    auth_headers,
    client_for,
    login,
    run_to_success,
    submit_queued,
)
from tidal.models import UsageRecord

PERIOD = "2026-11"


async def test_settlement_generate_confirm_settle(stack) -> None:
    async with client_for(stack.apiserver) as api:
        employee_token, tenant_id = await login(api, "u1")
        task_id = await submit_queued(api, employee_token)
        await run_to_success(stack, task_id)
        await stack.usage.record(
            UsageRecord(
                tenant_id=tenant_id,
                task_id=task_id,
                ts=stack.clock.now(),
                tokens=2500,
                cpu_seconds=7200.0,
            )
        )

        admin_token, _ = await login(api, "admin", role="platform-admin")
        admin = auth_headers(admin_token)

        forbidden = await api.post(
            "/api/v1/settlements/generate",
            json={"tenant_id": tenant_id, "period": PERIOD},
            headers=auth_headers(employee_token),
        )
        assert forbidden.status_code == 403

        generated = await api.post(
            "/api/v1/settlements/generate",
            json={"tenant_id": tenant_id, "period": PERIOD},
            headers=admin,
        )
        assert generated.status_code == 201, generated.text
        record = generated.json()["data"]
        assert record["state"] == "pending"
        assert record["tenant_id"] == tenant_id
        assert record["cpu_hours"] == 2.0
        assert record["tokens"] == 2500
        assert record["task_count"] == 1
        assert Decimal(str(record["amount"])) == Decimal("5.25")
        assert record["currency"] == "CNY"

        employee_confirm = await api.post(
            f"/api/v1/settlements/{record['id']}/confirm",
            headers=auth_headers(employee_token),
        )
        assert employee_confirm.status_code == 403

        confirmed = await api.post(
            f"/api/v1/settlements/{record['id']}/confirm", headers=admin
        )
        assert confirmed.status_code == 200, confirmed.text
        assert confirmed.json()["data"]["state"] == "confirmed"
        assert confirmed.json()["data"]["confirmed_by"] == "admin"

        settled = await api.post(
            f"/api/v1/settlements/{record['id']}/settle", headers=admin
        )
        assert settled.status_code == 200, settled.text
        assert settled.json()["data"]["state"] == "settled"
        assert settled.json()["data"]["settled_at"] is not None

        listing = await api.get(
            "/api/v1/settlements", params={"period": PERIOD}, headers=admin
        )
        assert listing.status_code == 200, listing.text
        assert [row["id"] for row in listing.json()["data"]] == [record["id"]]

    assert await stack.audit.verify_chain() is True
    entries, _ = await stack.audit.query(tenant_id, 1, 200)
    actions = {entry.action for entry in entries}
    assert {"settlement.generated", "settlement.confirmed", "settlement.settled"} <= actions
    settled_entry = next(
        entry for entry in entries if entry.action == "settlement.settled"
    )
    assert settled_entry.payload["from_state"] == "confirmed"
    assert settled_entry.payload["to_state"] == "settled"