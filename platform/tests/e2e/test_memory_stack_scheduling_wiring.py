"""X1: memory stack shares one scheduling policy/live store with the scheduler.

Before this wiring the apiserver created its own ``MemoryPolicyStore`` and
``MemoryLiveStore``, so an admin edit never reached the scheduler loop and the
live API never observed the scheduler snapshot.  This test pins the shared
instances through a real ASGI request plus a real scheduler cycle.
"""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

from services.wiring.memory_stack import build_memory_stack
from tests.unit.apiserver.conftest import headers_for


async def test_admin_policy_edit_reaches_scheduler_and_live_snapshot() -> None:
    stack = build_memory_stack()
    assert stack.policy_store is stack.apiserver.state.scheduling_policy_store
    assert stack.live_store is stack.apiserver.state.scheduling_live_store

    headers = headers_for(
        stack.settings, stack.clock, "admin", "tadmin", role="platform-admin"
    )
    async with AsyncClient(
        transport=ASGITransport(app=stack.apiserver, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as api:
        updated = await api.put(
            "/api/v1/admin/scheduling-policy",
            json={"volume": {"global_paused": True}},
            headers=headers,
        )
        assert updated.status_code == 200, updated.text
        assert updated.json()["data"]["version"] == 1

        await stack.run_scheduler(stack.clock.now())

        live = await api.get("/api/v1/scheduling/live", headers=headers)
        assert live.status_code == 200, live.text
        payload = live.json()["data"]
        assert payload["source"] == "scheduler"
        assert payload["paused"] is True
        assert payload["policy_version"] == 1

    policy = await stack.policy_store.load()
    assert policy is not None and policy.volume.global_paused is True