"""PEP-4 is wired into the real usage CSV export path (deny + audit)."""

from __future__ import annotations

from datetime import timedelta

from httpx import ASGITransport, AsyncClient

from services.apiserver.app import create_app
from services.apiserver.repository.memory import memory_bundle
from tests.unit.apiserver.conftest import (
    FIXED_NOW,
    FixedClock,
    headers_for,
    make_settings,
    seed_tenant,
)
from tidal.org import Membership, OrgKind, OrgUnit


async def test_terminated_member_cannot_export_usage_rows() -> None:
    clock = FixedClock()
    settings = make_settings()
    bundle = memory_bundle(clock=clock.now)
    app = create_app(settings, bundle)
    await seed_tenant(bundle, "t1", "u1")

    directory = app.state.org_directory
    await directory.save(
        OrgUnit(id="dept", kind=OrgKind.GROUP, name="Dept", path="dept")
    )
    await directory.save_membership(
        Membership(
            uid="u1",
            org_unit_id="dept",
            valid_from=FIXED_NOW - timedelta(days=30),
            status="terminated",
        )
    )
    headers = headers_for(settings, clock, "u1", "t1")
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://t",
    ) as client:
        response = await client.get(
            "/api/v1/usage/daily?from=2026-11-20&to=2026-11-20&format=csv",
            headers=headers,
        )
    assert response.status_code == 403, response.text
    assert "usage export denied" in response.json()["error"]["message"]
    assert "subject_inactive" in response.json()["error"]["message"]

    entries, _total = await bundle.audits.query(None, 1, 100)
    export_events = [entry for entry in entries if entry.action == "data.export"]
    assert export_events
    assert export_events[-1].payload["decision"] == "deny"
    assert export_events[-1].payload["reason"] == "subject_inactive"