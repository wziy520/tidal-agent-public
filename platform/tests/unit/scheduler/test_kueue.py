"""S-05: Kueue ClusterQueue desired state and idempotent JSON patch."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from services.scheduler.kueue import (
    KueueReconciler,
    MemoryCqLock,
    agent_patch,
    inference_patch,
)
from services.scheduler.window_state import (
    ClusterQueueDesired,
    WindowDecision,
    WindowPhase,
    desired_cluster_queue,
)
from tests.conftest import FIXED_NOW
from tidal.config import TidalSettings
from tidal.errors import Conflict


def decision(phase: WindowPhase) -> WindowDecision:
    return WindowDecision(
        phase=phase,
        eligible=phase is not WindowPhase.CLOSED,
        window_open=phase is not WindowPhase.CLOSED,
        changed=True,
        reason="test",
        next_transition_at=None,
        drain_at=None,
    )


def agent_cq(stop_policy: str | None = "Hold", nominal: int = 20000) -> dict[str, Any]:
    spec: dict[str, Any] = {
        "resourceGroups": [
            {
                "flavors": [
                    {
                        "name": "default",
                        "resources": [
                            {"name": "cpu", "nominalQuota": nominal},
                            {"name": "memory", "nominalQuota": "1Ti"},
                        ],
                    }
                ]
            }
        ]
    }
    if stop_policy is not None:
        spec["stopPolicy"] = stop_policy
    return {"metadata": {"name": "cq-tidal-agent", "resourceVersion": "7"}, "spec": spec}


def inference_cq(lending: int = 60000) -> dict[str, Any]:
    return {
        "metadata": {"name": "cq-inference", "resourceVersion": "9"},
        "spec": {
            "resourceGroups": [
                {
                    "flavors": [
                        {
                            "name": "gpu",
                            "resources": [
                                {"name": "nvidia.com/gpu", "nominalQuota": 10, "lendingLimit": lending}
                            ],
                        }
                    ]
                }
            ]
        },
    }


class FakeClient:
    def __init__(self, agent: dict[str, Any] | None = None, inference: dict[str, Any] | None = None) -> None:
        self.agent = agent or agent_cq()
        self.inference = inference or inference_cq()
        self.patches: list[tuple[str, list[dict[str, Any]]]] = []
        self.fail_conflicts = 0
        self.get_error: Exception | None = None
        self.gets = 0

    async def get(self, name: str) -> dict[str, Any]:
        self.gets += 1
        if self.get_error is not None:
            raise self.get_error
        return copy.deepcopy(self.agent if name == "cq-tidal-agent" else self.inference)

    async def patch(self, name: str, patch: list[dict[str, Any]]) -> dict[str, Any]:
        if self.fail_conflicts > 0:
            self.fail_conflicts -= 1
            raise Conflict("resourceVersion conflict")
        self.patches.append((name, patch))
        return {}


def reconciler(client, **kwargs) -> KueueReconciler:
    settings = kwargs.pop("settings", TidalSettings())
    return KueueReconciler(
        client,
        settings,
        sleep=kwargs.pop("sleep", _no_sleep),
        jitter=kwargs.pop("jitter", lambda: 0.0),
        **kwargs,
    )


async def _no_sleep(seconds: float) -> None:
    return None


def test_desired__phase_mapping() -> None:
    rec = reconciler(FakeClient())
    open_desired = rec.desired(decision(WindowPhase.OPEN), now=FIXED_NOW)
    assert open_desired == ClusterQueueDesired(20000, None, 60000)
    paused = rec.desired(decision(WindowPhase.PAUSED_BY_SLO), now=FIXED_NOW)
    assert paused.agent_stop_policy == "Hold"
    draining = rec.desired(decision(WindowPhase.DRAINING), now=FIXED_NOW)
    assert draining.agent_stop_policy == "HoldAndDrain"
    closed = rec.desired(decision(WindowPhase.CLOSED), now=FIXED_NOW)
    assert closed == ClusterQueueDesired(0, "HoldAndDrain", 0)


def test_agent_patch__stop_policy_and_nominal_diff() -> None:
    patch = agent_patch(agent_cq("Hold", 20000), ClusterQueueDesired(20000, None, 60000))
    assert patch[0] == {"op": "test", "path": "/metadata/resourceVersion", "value": "7"}
    paths = {item["path"]: item["value"] for item in patch if item["op"] != "test"}
    assert paths["/spec/stopPolicy"] is None
    assert "/spec/resourceGroups/0/flavors/0/resources/0/nominalQuota" not in paths


def test_agent_patch__stop_policy_absent__adds_field() -> None:
    patch = agent_patch(agent_cq(stop_policy=None, nominal=0), ClusterQueueDesired(0, "Hold", 0))
    stop = [item for item in patch if item["path"] == "/spec/stopPolicy"]
    assert stop and stop[0]["op"] == "add"
    assert stop[0]["value"] == "Hold"


def test_agent_patch__no_diff__empty() -> None:
    assert agent_patch(agent_cq("Hold", 20000), ClusterQueueDesired(20000, "Hold", 60000)) == []


def test_inference_patch__lending_limit() -> None:
    patch = inference_patch(inference_cq(60000), ClusterQueueDesired(20000, None, 30000))
    assert patch[0]["op"] == "test"
    assert patch[1]["path"].endswith("/lendingLimit")
    assert patch[1]["value"] == 30000


def test_inference_patch__no_diff__empty() -> None:
    assert inference_patch(inference_cq(60000), ClusterQueueDesired(20000, None, 60000)) == []


async def test_reconcile__no_diff__no_patch() -> None:
    client = FakeClient(agent_cq("Hold", 20000), inference_cq(60000))
    rec = reconciler(client)
    desired = ClusterQueueDesired(20000, "Hold", 60000)
    assert await rec.reconcile(desired, fence=3) is True
    assert client.patches == []
    assert rec.applied == desired


async def test_reconcile__open__patches_both_cqs() -> None:
    client = FakeClient(agent_cq("Hold", 20000), inference_cq(60000))
    rec = reconciler(client)
    desired = ClusterQueueDesired(20000, None, 30000)
    assert await rec.reconcile(desired, fence=4) is True
    names = [name for name, _ in client.patches]
    assert names == ["cq-tidal-agent", "cq-inference"]


async def test_reconcile__conflict__retries_then_succeeds() -> None:
    client = FakeClient()
    client.fail_conflicts = 2
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    rec = reconciler(client, sleep=record_sleep)
    desired = ClusterQueueDesired(20000, None, 60000)
    assert await rec.reconcile(desired, fence=5) is True
    assert len(sleeps) == 2
    assert client.patches


async def test_reconcile__conflict_persistent__false_after_three_attempts() -> None:
    client = FakeClient()
    client.fail_conflicts = 99
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    rec = reconciler(client, sleep=record_sleep, max_retries=3)
    assert await rec.reconcile(ClusterQueueDesired(20000, None, 60000), fence=6) is False
    assert len(client.patches) == 0
    assert len(sleeps) == 2


async def test_reconcile__lock_unavailable__skips() -> None:
    class BusyLock:
        async def acquire(self) -> bool:
            return False

        async def release(self) -> None:
            raise AssertionError("must not release")

    client = FakeClient()
    rec = reconciler(client, lock=BusyLock())
    assert await rec.reconcile(ClusterQueueDesired(20000, None, 60000), fence=7) is False
    assert client.gets == 0


async def test_reconcile__lock_released_after_patch() -> None:
    client = FakeClient()

    class RecordingLock(MemoryCqLock):
        def __init__(self) -> None:
            super().__init__()
            self.released = 0

        async def release(self) -> None:
            self.released += 1
            await super().release()

    recorder = RecordingLock()
    rec = reconciler(client, lock=recorder)
    await rec.reconcile(ClusterQueueDesired(20000, None, 60000), fence=8)
    assert recorder.released == 1


async def test_reconcile__get_failure__false() -> None:
    client = FakeClient()
    client.get_error = RuntimeError("api down")
    rec = reconciler(client)
    assert await rec.reconcile(ClusterQueueDesired(20000, None, 60000), fence=9) is False


async def test_memory_lock__second_acquire_busy() -> None:
    lock = MemoryCqLock()
    assert await lock.acquire() is True
    assert await lock.acquire() is False
    await lock.release()
    assert await lock.acquire() is True


def test_desired_cluster_queue_helper_reuse() -> None:
    direct = desired_cluster_queue(
        decision(WindowPhase.OPEN), night_cpu=1, lend_limit=2, now=FIXED_NOW
    )
    assert direct.agent_nominal_cpu == 1

async def test_redis_cq_lock__mutual_exclusion() -> None:
    import fakeredis.aioredis

    from services.scheduler.kueue import RedisCqLock

    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    first = RedisCqLock(redis, "tidal:cq:patch", ttl_s=5)
    second = RedisCqLock(redis, "tidal:cq:patch", ttl_s=5)
    assert await first.acquire() is True
    assert await second.acquire() is False
    await first.release()
    assert await second.acquire() is True
    await second.release()
    await redis.aclose()


def test_agent_patch__missing_resource_version__empty() -> None:
    cq = agent_cq("Hold", 20000)
    cq["metadata"].pop("resourceVersion")
    assert agent_patch(cq, ClusterQueueDesired(1, "Hold", 0)) == []


def test_agent_patch__no_cpu_resource__only_stop_patch() -> None:
    cq = agent_cq("Hold", 20000)
    cq["spec"]["resourceGroups"][0]["flavors"][0]["resources"] = [
        {"name": "memory", "nominalQuota": "1Ti"}
    ]
    patch = agent_patch(cq, ClusterQueueDesired(10, None, 0))
    assert [item["path"] for item in patch if item["op"] != "test"] == [
        "/spec/stopPolicy"
    ]


def test_inference_patch__no_resource_or_missing_rv__empty() -> None:
    cq = inference_cq()
    cq["spec"]["resourceGroups"] = []
    assert inference_patch(cq, ClusterQueueDesired(1, None, 1)) == []
    cq = inference_cq()
    cq["metadata"].pop("resourceVersion")
    assert inference_patch(cq, ClusterQueueDesired(1, None, 1)) == []


def test_inference_patch__absent_lending_limit__add() -> None:
    cq = inference_cq()
    cq["spec"]["resourceGroups"][0]["flavors"][0]["resources"][0].pop("lendingLimit")
    patch = inference_patch(cq, ClusterQueueDesired(1, None, 123))
    assert patch[1]["op"] == "add"
    assert patch[1]["value"] == 123


def test_find_lending__gpu_fallback() -> None:
    from services.scheduler.kueue import _find_lending

    cq = {
        "spec": {
            "resourceGroups": [
                {
                    "flavors": [
                        {
                            "resources": [
                                {"name": "nvidia.com/gpu", "nominalQuota": 8}
                            ]
                        }
                    ]
                }
            ]
        }
    }
    located = _find_lending(cq)
    assert located is not None and located[3]["name"] == "nvidia.com/gpu"


async def test_custom_objects_client__get_patch_and_close() -> None:
    from services.scheduler.kueue import CustomObjectsClusterQueueClient

    class FakeApi:
        def __init__(self) -> None:
            self.calls = []

        async def get_cluster_custom_object(self, **kwargs):
            self.calls.append(("get", kwargs))
            return {"metadata": {"name": kwargs["name"]}}

        async def patch_cluster_custom_object(self, **kwargs):
            self.calls.append(("patch", kwargs))
            return {"patched": True}

    api = FakeApi()
    client = CustomObjectsClusterQueueClient(api)
    assert (await client.get("cq"))["metadata"]["name"] == "cq"
    assert (await client.patch("cq", [{"op": "add", "path": "/x", "value": 1}])) == {
        "patched": True
    }
    assert api.calls[1][1]["_content_type"] == "application/json-patch+json"

    class Closable:
        def __init__(self) -> None:
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1

    closable = Closable()
    client._api_client = closable
    await client.close()
    assert closable.closed == 1


async def test_custom_objects_client__api_exception_409_conflict() -> None:
    from kubernetes_asyncio.client import ApiException

    from services.scheduler.kueue import CustomObjectsClusterQueueClient

    class BoomApi:
        async def get_cluster_custom_object(self, **kwargs):
            raise ApiException(status=409)

        async def patch_cluster_custom_object(self, **kwargs):
            raise ApiException(status=409)

    client = CustomObjectsClusterQueueClient(BoomApi())
    with pytest.raises(Conflict):
        await client.get("cq")
    with pytest.raises(Conflict):
        await client.patch("cq", [])


async def test_custom_objects_client__other_api_exception_propagates() -> None:
    from kubernetes_asyncio.client import ApiException

    from services.scheduler.kueue import CustomObjectsClusterQueueClient

    class BoomApi:
        async def get_cluster_custom_object(self, **kwargs):
            raise ApiException(status=500)

    with pytest.raises(ApiException):
        await CustomObjectsClusterQueueClient(BoomApi()).get("cq")
