"""Real chargeback settlement: generation, state machine, RBAC and audits (D-016)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from services.apiserver.repository.settlements import (
    MemorySettlementRepo,
    PgSettlementRepo,
    SettlementPricing,
    SettlementRow,
)
from tests.unit.apiserver.conftest import (
    FixedClock,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
    seed_usage,
)

PERIOD = "2026-11"
PRICING = SettlementPricing(
    cpu_hour=Decimal("2.00"), per_1k_tokens=Decimal("0.50"), currency="CNY"
)
SETTINGS = make_settings(
    cost_cpu_hour=2.0, cost_per_1k_tokens=0.5, settlement_currency="CNY"
)


def auth_headers(uid: str, tenant_id: str, role: str) -> dict[str, str]:
    return headers_for(SETTINGS, FixedClock(), uid, tenant_id, role)


@pytest.fixture
def app(clock):
    return create_app(SETTINGS, memory_bundle(clock=clock.now))


@pytest.fixture
async def client(app):
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as http_client:
        yield http_client


@pytest.fixture
def bundle(app):
    return app.state.repos


async def seed_world(bundle):
    await seed_tenant(bundle, "t1", "emp1")
    await seed_tenant(bundle, "t2", "emp2")
    await seed_tenant(bundle, "tadmin", "admin1")
    await seed_task(bundle, tenant_id="t1", owner_uid="emp1", task_id="task-a")
    await seed_task(bundle, tenant_id="t1", owner_uid="emp1", task_id="task-b")
    await seed_task(bundle, tenant_id="t2", owner_uid="emp2", task_id="task-c")
    await seed_usage(
        bundle,
        "t1",
        task_id="task-a",
        cpu_seconds=3600.0,
        tokens=1000,
        ts=datetime(2026, 11, 3, 10, tzinfo=UTC),
    )
    await seed_usage(
        bundle,
        "t1",
        task_id="task-b",
        cpu_seconds=3600.0,
        tokens=1000,
        ts=datetime(2026, 11, 17, 10, tzinfo=UTC),
    )
    await seed_usage(
        bundle,
        "t2",
        task_id="task-c",
        cpu_seconds=1800.0,
        tokens=500,
        ts=datetime(2026, 11, 5, 10, tzinfo=UTC),
    )
    await seed_usage(
        bundle,
        "t1",
        task_id="old",
        cpu_seconds=999.0,
        tokens=999,
        ts=datetime(2026, 10, 31, 23, tzinfo=UTC),
    )


def test_pricing_amount_legacy_total_and_split_output_price():
    legacy = SettlementPricing(
        cpu_hour=Decimal("2.00"), per_1k_tokens=Decimal("0.50")
    )
    assert legacy.amount(1.0, 1000) == Decimal("2.50")

    split = SettlementPricing(
        cpu_hour=Decimal("2.00"),
        per_1k_tokens=Decimal("0.50"),
        per_1k_completion_tokens=Decimal("1.50"),
    )
    # 1000 input @0.5/1k + 500 output @1.5/1k
    assert split.amount(0.0, 1500, tokens_in=1000, tokens_out=500) == Decimal(
        "1.25"
    )
    # Completion price unset falls back to the input price.
    fallback = SettlementPricing(
        cpu_hour=Decimal("0"), per_1k_tokens=Decimal("0.50")
    )
    assert fallback.amount(0.0, 2000, tokens_in=1000, tokens_out=1000) == (
        Decimal("1.00")
    )


async def test_memory_generate_computes_amount_and_is_idempotent(bundle):
    await seed_world(bundle)
    repo = MemorySettlementRepo(
        bundle.usage, bundle.tasks, clock=bundle.clock, pricing=PRICING
    )
    record = await repo.generate("t1", PERIOD)
    assert record.tenant_id == "t1"
    assert record.period == PERIOD
    assert record.cpu_hours == pytest.approx(2.0)
    assert record.tokens == 2000
    assert record.task_count == 2
    assert record.amount == Decimal("5.00")
    assert record.currency == "CNY"
    assert record.state == "pending"
    again = await repo.generate("t1", PERIOD)
    assert again.id == record.id


async def test_memory_generate_rejects_bad_period(bundle):
    from tidal.errors import ValidationError

    repo = MemorySettlementRepo(
        bundle.usage, bundle.tasks, clock=bundle.clock, pricing=PRICING
    )
    with pytest.raises(ValidationError):
        await repo.generate("t1", "2026-13")


async def test_memory_transition_lifecycle(bundle):
    from tidal.errors import InvalidTransition

    repo = MemorySettlementRepo(
        bundle.usage, bundle.tasks, clock=bundle.clock, pricing=PRICING
    )
    record = await repo.generate("t1", PERIOD)
    confirmed = await repo.transition(record.id, "confirmed", "admin1")
    assert confirmed.state == "confirmed"
    assert confirmed.confirmed_by == "admin1"
    with pytest.raises(InvalidTransition):
        await repo.transition(record.id, "pending", "admin1")
    settled = await repo.transition(record.id, "settled", "admin1")
    assert settled.state == "settled"
    assert settled.settled_at == bundle.clock()
    with pytest.raises(InvalidTransition):
        await repo.transition(record.id, "disputed", "admin1")


async def test_memory_dispute_review_loop(bundle):
    repo = MemorySettlementRepo(
        bundle.usage, bundle.tasks, clock=bundle.clock, pricing=PRICING
    )
    first = await repo.generate("t1", PERIOD)
    disputed = await repo.transition(first.id, "disputed", "admin1")
    assert disputed.state == "disputed"
    reviewed = await repo.transition(first.id, "confirmed", "admin2")
    assert reviewed.state == "confirmed"
    assert reviewed.confirmed_by == "admin2"


def _create_tables(sync_conn) -> None:
    from tidal.adapters.pg_schema import UsageRecordRow

    SettlementRow.__table__.create(sync_conn, checkfirst=True)
    UsageRecordRow.__table__.create(sync_conn, checkfirst=True)


async def test_pg_generate_and_transition(clock):
    from tidal.adapters.pg_schema import UsageRecordRow

    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(_create_tables)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        repo = PgSettlementRepo(factory, clock=clock.now, pricing=PRICING)
        async with factory() as session:
            session.add_all(
                [
                    UsageRecordRow(
                        id=1,
                        tenant_id="t1",
                        task_id="a",
                        ts=datetime(2026, 11, 2, tzinfo=UTC),
                        tokens=1000,
                        cpu_seconds=3600.0,
                    ),
                    UsageRecordRow(
                        id=2,
                        tenant_id="t1",
                        task_id="b",
                        ts=datetime(2026, 11, 3, tzinfo=UTC),
                        tokens=1000,
                        cpu_seconds=3600.0,
                    ),
                ]
            )
            await session.commit()
        record = await repo.generate("t1", PERIOD)
        assert record.cpu_hours == pytest.approx(2.0)
        assert record.tokens == 2000
        assert record.task_count == 2
        assert record.amount == Decimal("5.00")
        confirmed = await repo.transition(record.id, "confirmed", "admin1")
        assert confirmed.state == "confirmed" and confirmed.confirmed_by == "admin1"
        rows = await repo.list("t1", PERIOD)
        assert len(rows) == 1
    finally:
        await engine.dispose()


async def test_generate_requires_platform_admin(client, bundle):
    await seed_world(bundle)
    response = await client.post(
        "/api/v1/settlements/generate",
        json={"tenant_id": "t1", "period": PERIOD},
        headers=auth_headers("emp1", "t1", "employee"),
    )
    assert response.status_code == 403


async def test_generate_creates_pending_settlement(client, bundle):
    await seed_world(bundle)
    response = await client.post(
        "/api/v1/settlements/generate",
        json={"tenant_id": "t1", "period": PERIOD},
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert response.status_code == 201
    data = response.json()["data"]
    assert data["tenant_id"] == "t1"
    assert data["state"] == "pending"
    assert data["task_count"] == 2
    assert Decimal(str(data["amount"])) == Decimal("5.00")
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "settlement.generated" in [entry.action for entry in entries]


async def test_generate_unknown_tenant_is_404(client, bundle):
    await seed_world(bundle)
    response = await client.post(
        "/api/v1/settlements/generate",
        json={"tenant_id": "missing", "period": PERIOD},
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert response.status_code == 404


async def test_generate_validates_period(client, bundle):
    await seed_world(bundle)
    response = await client.post(
        "/api/v1/settlements/generate",
        json={"tenant_id": "t1", "period": "2026-13"},
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert response.status_code == 400


async def test_list_scope_tenant_admin(client, bundle):
    await seed_world(bundle)
    await bundle.settlements.generate("t1", PERIOD)
    await bundle.settlements.generate("t2", PERIOD)
    own = await client.get(
        "/api/v1/settlements",
        params={"period": PERIOD},
        headers=auth_headers("admin1", "t1", "tenant-admin"),
    )
    assert own.status_code == 200
    rows = own.json()["data"]
    assert [row["tenant_id"] for row in rows] == ["t1"]
    all_rows = await client.get(
        "/api/v1/settlements",
        params={"period": PERIOD},
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert {row["tenant_id"] for row in all_rows.json()["data"]} == {"t1", "t2"}


async def test_list_reports_effective_page_limit(client, bundle):
    await seed_world(bundle)
    await bundle.settlements.generate("t1", PERIOD)
    response = await client.get(
        "/api/v1/settlements",
        params={"period": PERIOD, "limit": 500},
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert response.status_code == 200
    assert response.json()["meta"]["limit"] == SETTINGS.settlement_page_max


async def test_list_forbidden_for_employee(client, bundle):
    response = await client.get(
        "/api/v1/settlements",
        params={"period": PERIOD},
        headers=auth_headers("emp1", "t1", "employee"),
    )
    assert response.status_code == 403


async def test_confirm_settle_and_audit(client, bundle):
    await seed_world(bundle)
    record = await bundle.settlements.generate("t1", PERIOD)
    confirm = await client.post(
        f"/api/v1/settlements/{record.id}/confirm",
        headers=auth_headers("admin1", "t1", "tenant-admin"),
    )
    assert confirm.status_code == 200
    assert confirm.json()["data"]["state"] == "confirmed"
    assert confirm.json()["data"]["confirmed_by"] == "admin1"
    settle = await client.post(
        f"/api/v1/settlements/{record.id}/settle",
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert settle.status_code == 200
    assert settle.json()["data"]["state"] == "settled"
    assert settle.json()["data"]["settled_at"] is not None
    entries, _ = await bundle.audits.query(None, 1, 50)
    actions = [entry.action for entry in entries]
    assert "settlement.confirmed" in actions
    assert "settlement.settled" in actions


async def test_tenant_admin_cannot_touch_other_tenant(client, bundle):
    await seed_world(bundle)
    record = await bundle.settlements.generate("t2", PERIOD)
    response = await client.post(
        f"/api/v1/settlements/{record.id}/confirm",
        headers=auth_headers("admin1", "t1", "tenant-admin"),
    )
    assert response.status_code == 404


async def test_illegal_transition_returns_409_and_audits(client, bundle):
    await seed_world(bundle)
    record = await bundle.settlements.generate("t1", PERIOD)
    response = await client.post(
        f"/api/v1/settlements/{record.id}/settle",
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "INVALID_TRANSITION"
    entries, _ = await bundle.audits.query(None, 1, 50)
    assert "settlement.transition_rejected" in [entry.action for entry in entries]


async def test_dispute_then_reconfirm(client, bundle):
    await seed_world(bundle)
    record = await bundle.settlements.generate("t1", PERIOD)
    dispute = await client.post(
        f"/api/v1/settlements/{record.id}/dispute",
        headers=auth_headers("admin1", "t1", "tenant-admin"),
    )
    assert dispute.status_code == 200
    assert dispute.json()["data"]["state"] == "disputed"
    confirm = await client.post(
        f"/api/v1/settlements/{record.id}/confirm",
        headers=auth_headers("root", "platform", "platform-admin"),
    )
    assert confirm.status_code == 200
    assert confirm.json()["data"]["state"] == "confirmed"