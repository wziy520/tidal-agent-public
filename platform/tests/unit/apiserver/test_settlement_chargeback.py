"""D10: BU chargeback rollup over generated settlements."""

from __future__ import annotations

from datetime import UTC, datetime

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.auth.deps import get_current_user
from services.apiserver.auth.jwt import Principal
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import FixedClock, headers_for, make_settings
from tidal.models import Tenant, TenantQuota, UsageRecord

CLOCK_NOW = datetime(2026, 11, 20, 13, 0, tzinfo=UTC)
PERIOD = "2026-11"


def _tenant(tenant_id: str, *, bu: str | None, org_unit_id: str | None = None):
    return Tenant(
        id=tenant_id,
        owner_uid=f"owner-{tenant_id}",
        display_name=tenant_id,
        kind="team",
        namespace=f"tidal-t-{tenant_id}",
        quota=TenantQuota(),
        created_at=CLOCK_NOW,
        bu=bu,
        org_unit_id=org_unit_id,
    )


def _usage(tenant_id: str, *, cpu_seconds: float, tokens_in: int, tokens_out: int):
    return UsageRecord(
        tenant_id=tenant_id,
        task_id=f"task-{tenant_id}",
        ts=CLOCK_NOW,
        tokens=tokens_in + tokens_out,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        cpu_seconds=cpu_seconds,
    )


async def _setup(clock: FixedClock):
    settings = make_settings(
        cost_cpu_hour=2.0,
        cost_per_1k_tokens=0.5,
        cost_per_1k_completion_tokens=1.5,
    )
    bundle = memory_bundle(clock=clock.now)
    for tenant in (
        _tenant("t-auto-1", bu="auto"),
        _tenant("t-auto-2", bu="auto"),
        _tenant("t-ou", bu=None, org_unit_id="bu-power"),
        _tenant("t-none", bu=None),
    ):
        await bundle.tenants.save(tenant)
    await bundle.usage.record(
        _usage("t-auto-1", cpu_seconds=3600, tokens_in=1000, tokens_out=500)
    )
    await bundle.usage.record(
        _usage("t-auto-2", cpu_seconds=1800, tokens_in=2000, tokens_out=0)
    )
    await bundle.usage.record(
        _usage("t-ou", cpu_seconds=0, tokens_in=0, tokens_out=0)
    )
    await bundle.usage.record(
        _usage("t-none", cpu_seconds=0, tokens_in=1000, tokens_out=0)
    )
    app = create_app(settings, bundle)
    return app


async def _client(app) -> AsyncClient:
    return AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    )


async def test_chargeback_groups_settlements_by_bu() -> None:
    clock = FixedClock(CLOCK_NOW)
    app = await _setup(clock)
    admin = Principal(uid="admin", tenant_id="t1", role="platform-admin")
    app.dependency_overrides[get_current_user] = lambda: admin
    headers = headers_for(
        app.state.settings, clock, "admin", "tadmin", role="platform-admin"
    )

    async with await _client(app) as api:
        response = await api.post(
            "/api/v1/settlements/chargeback",
            json={"period": PERIOD},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        body = response.json()["data"]
        assert body["period"] == PERIOD
        assert body["currency"] == "CNY"
        assert body["total_amount"] == "5.75"
        lines = {line["bu"]: line for line in body["lines"]}
        assert set(lines) == {"auto", "bu-power", "unassigned"}
        assert lines["auto"]["tenant_count"] == 2
        assert lines["auto"]["amount"] == "5.25"
        assert lines["auto"]["tokens"] == 3500
        assert lines["auto"]["cpu_hours"] == 1.5
        assert len(lines["auto"]["settlement_ids"]) == 2
        assert lines["bu-power"]["tenant_count"] == 1
        assert lines["unassigned"]["amount"] == "0.50"

    entries, _ = await app.state.repos.audits.query(None, 1, 100)
    chargebacks = [
        entry for entry in entries if entry.action == "settlement.chargeback_generated"
    ]
    assert len(chargebacks) == 1
    assert chargebacks[0].payload["period"] == PERIOD
    assert chargebacks[0].payload["tenant_count"] == 4


async def test_chargeback_requires_platform_admin() -> None:
    clock = FixedClock(CLOCK_NOW)
    app = await _setup(clock)
    employee = Principal(uid="u1", tenant_id="t1", role="employee")
    app.dependency_overrides[get_current_user] = lambda: employee
    headers = headers_for(app.state.settings, clock, "u1", "t1", role="employee")

    async with await _client(app) as api:
        denied = await api.post(
            "/api/v1/settlements/chargeback",
            json={"period": PERIOD},
            headers=headers,
        )
        assert denied.status_code == 403

        bad = await api.post(
            "/api/v1/settlements/chargeback",
            json={"period": "2026-13"},
            headers=headers,
        )
        assert bad.status_code in {400, 403, 422}