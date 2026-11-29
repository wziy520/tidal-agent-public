"""T-13: daily usage aggregation, showback cost and CSV export."""

from __future__ import annotations

import csv
import io
from contextlib import asynccontextmanager
from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    headers_for,
    make_settings,
    seed_task,
    seed_tenant,
    seed_usage,
)
from tidal.org import Membership
from tidal.statemachine import TaskState


@asynccontextmanager
async def cost_app(clock, **overrides):
    settings = make_settings(cost_cpu_hour=2.0, cost_per_1k_tokens=0.5, **overrides)
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")
    # P1-3: identities without a membership row are fail-closed (suspended),
    # so seed the dev user's employment record explicitly.
    await app.state.org_directory.save_membership(
        Membership(
            uid="u1",
            org_unit_id="dept-1",
            valid_from=clock.now() - timedelta(days=1),
        )
    )
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        yield settings, bundle, client


async def _seed_day(bundle, task_state: TaskState = TaskState.SUCCEEDED):
    await seed_task(
        bundle,
        tenant_id="t1",
        owner_uid="u1",
        state=task_state,
        created_at=FIXED_NOW,
    )


async def test_daily_json_row_and_cost(clock):
    async with cost_app(clock) as (settings, bundle, client):
        await _seed_day(bundle, TaskState.SUCCEEDED)
        await _seed_day(bundle, TaskState.FAILED)
        await seed_usage(bundle, "t1", tokens=1000, cpu_seconds=3600)
        headers = headers_for(settings, clock, "u1", "t1")
        response = await client.get(
            "/api/v1/usage/daily?from=2026-11-20&to=2026-11-20", headers=headers
        )
        assert response.status_code == 200
        rows = response.json()["data"]
        assert len(rows) == 1
        row = rows[0]
        assert row["task_count"] == 2
        assert row["succeeded"] == 1
        assert row["failed"] == 1
        assert row["success_rate"] == 0.5
        assert row["tokens_in"] == 1000
        assert row["cpu_hours"] == 1.0
        assert row["cost_estimate"] == 2.5
        assert response.json()["meta"]["total"] == 1


async def test_daily_row_reports_input_and_output_tokens_with_split_pricing(clock):
    async with cost_app(clock, cost_per_1k_completion_tokens=1.5) as (
        settings,
        bundle,
        client,
    ):
        await _seed_day(bundle, TaskState.SUCCEEDED)
        await seed_usage(
            bundle,
            "t1",
            tokens=1500,
            tokens_in=1000,
            tokens_out=500,
            cpu_seconds=0,
        )
        headers = headers_for(settings, clock, "u1", "t1")
        response = await client.get(
            "/api/v1/usage/daily?from=2026-11-20&to=2026-11-20", headers=headers
        )
        row = response.json()["data"][0]
        assert row["tokens_in"] == 1000
        assert row["tokens_out"] == 500
        # 1000/1000*0.5 + 500/1000*1.5 = 0.5 + 0.75
        assert row["cost_estimate"] == 1.25


async def test_zero_denominator_success_rate(clock):
    async with cost_app(clock) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        response = await client.get(
            "/api/v1/usage/daily?from=2026-11-19&to=2026-11-19", headers=headers
        )
        row = response.json()["data"][0]
        assert row["task_count"] == 0
        assert row["success_rate"] == 0.0


async def test_csv_export(clock):
    async with cost_app(clock) as (settings, bundle, client):
        await _seed_day(bundle, TaskState.SUCCEEDED)
        await seed_usage(bundle, "t1", tokens=2000, cpu_seconds=7200)
        headers = headers_for(settings, clock, "u1", "t1")
        response = await client.get(
            "/api/v1/usage/daily?from=2026-11-20&to=2026-11-20&format=csv",
            headers=headers,
        )
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/csv")
        assert "attachment" in response.headers["content-disposition"]
        assert response.text.startswith("﻿date,tenant_id,task_count")
        reader = list(csv.reader(io.StringIO(response.text.lstrip("﻿"))))
        assert reader[0] == [
            "date",
            "tenant_id",
            "task_count",
            "succeeded",
            "failed",
            "success_rate",
            "tokens_in",
            "tokens_out",
            "cpu_hours",
            "cost_estimate",
        ]
        assert reader[1][0] == "2026-11-20"
        assert reader[1][2] == "1"
        assert reader[1][6] == "2000"
        assert reader[1][7] == "0"
        assert reader[1][8] == "2.000000"


async def test_range_validation(clock):
    async with cost_app(clock) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        too_long = await client.get(
            "/api/v1/usage/daily?from=2025-01-01&to=2026-11-20", headers=headers
        )
        assert too_long.status_code == 400
        inverted = await client.get(
            "/api/v1/usage/daily?from=2026-11-21&to=2026-11-20", headers=headers
        )
        assert inverted.status_code == 400


async def test_cross_tenant_usage_forbidden(clock):
    async with cost_app(clock) as (settings, bundle, client):
        headers = headers_for(settings, clock, "u1", "t1")
        response = await client.get(
            "/api/v1/usage/daily?tenant_id=t2", headers=headers
        )
        assert response.status_code == 403


async def test_platform_admin_can_report_other_tenant(clock):
    async with cost_app(clock) as (settings, bundle, client):
        await seed_tenant(bundle, "t2", "u2")
        headers = headers_for(settings, clock, "root", "t1", role="platform-admin")
        response = await client.get(
            "/api/v1/usage/daily?tenant_id=t2&from=2026-11-20&to=2026-11-20",
            headers=headers,
        )
        assert response.status_code == 200
        assert response.json()["data"][0]["tenant_id"] == "t2"