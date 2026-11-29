"""Single-writer ClusterQueue reconciler for Kueue (S-05).

The scheduler is the only component allowed to patch ``ClusterQueue``:
watchdog publishes gate state, the scheduler translates the window phase into
``stopPolicy``/``nominalQuota``/``lendingLimit``.  Patches are JSON Patch with
a ``test`` op on ``metadata.resourceVersion``; 409 conflicts are retried up to
three times with exponential backoff and jitter.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any, Protocol

from services.scheduler.window_state import (
    ClusterQueueDesired,
    WindowDecision,
    desired_cluster_queue,
)
from tidal.adapters.redisx import RedisLock
from tidal.config import TidalSettings
from tidal.errors import Conflict

logger = logging.getLogger(__name__)

AGENT_CQ = "cq-tidal-agent"
INFERENCE_CQ = "cq-inference"
KUEUE_GROUP = "kueue.x-k8s.io"
KUEUE_VERSION = "v1beta2"
DEFAULT_MAX_RETRIES = 3
DEFAULT_RETRY_BASE_S = 0.05


class ClusterQueueClient(Protocol):
    async def get(self, name: str) -> dict[str, Any]: ...

    async def patch(self, name: str, patch: list[dict[str, Any]]) -> dict[str, Any]: ...


class CqLock(Protocol):
    async def acquire(self) -> bool: ...

    async def release(self) -> None: ...


class MemoryCqLock:
    """Single-process mutex used by tests; Redis lock is used in production."""

    def __init__(self) -> None:
        self._held = False

    async def acquire(self) -> bool:
        if self._held:
            return False
        self._held = True
        return True

    async def release(self) -> None:
        self._held = False


class RedisCqLock:
    """Cross-replica mutex serialising ClusterQueue patches (Spec §3.2)."""

    def __init__(self, redis: object, key: str = "tidal:cq:patch", ttl_s: float = 5.0) -> None:
        self._lock = RedisLock(redis, key, ttl_s=ttl_s)  # type: ignore[arg-type]

    async def acquire(self) -> bool:
        return await self._lock.acquire()

    async def release(self) -> None:
        await self._lock.release()


def _resource_groups(cq: dict[str, Any]) -> list[dict[str, Any]]:
    return list(cq.get("spec", {}).get("resourceGroups", []) or [])


def _iter_resources(cq: dict[str, Any]):
    for gi, group in enumerate(_resource_groups(cq)):
        for fi, flavor in enumerate(group.get("flavors", []) or []):
            for ri, resource in enumerate(flavor.get("resources", []) or []):
                yield gi, fi, ri, resource


def _find_cpu(cq: dict[str, Any]) -> tuple[int, int, int, dict[str, Any]] | None:
    for gi, fi, ri, resource in _iter_resources(cq):
        if resource.get("name") == "cpu":
            return gi, fi, ri, resource
    return None


def _find_lending(cq: dict[str, Any]) -> tuple[int, int, int, dict[str, Any]] | None:
    fallback = None
    for gi, fi, ri, resource in _iter_resources(cq):
        if "lendingLimit" in resource:
            return gi, fi, ri, resource
        if fallback is None and "gpu" in str(resource.get("name", "")):
            fallback = (gi, fi, ri, resource)
    return fallback


def _resource_path(gi: int, fi: int, ri: int, field: str) -> str:
    return f"/spec/resourceGroups/{gi}/flavors/{fi}/resources/{ri}/{field}"


def _test_op(cq: dict[str, Any]) -> list[dict[str, Any]]:
    version = cq.get("metadata", {}).get("resourceVersion")
    if version is None:
        return []
    return [{"op": "test", "path": "/metadata/resourceVersion", "value": version}]


def agent_patch(
    cq: dict[str, Any], desired: ClusterQueueDesired
) -> list[dict[str, Any]]:
    test = _test_op(cq)
    if not test:
        return []
    spec = cq.get("spec", {}) or {}
    patch = list(test)
    current_stop = spec.get("stopPolicy")
    if current_stop != desired.agent_stop_policy:
        op = "replace" if "stopPolicy" in spec else "add"
        patch.append(
            {"op": op, "path": "/spec/stopPolicy", "value": desired.agent_stop_policy}
        )
    located = _find_cpu(cq)
    if located is not None:
        gi, fi, ri, resource = located
        if resource.get("nominalQuota") != desired.agent_nominal_cpu:
            patch.append(
                {
                    "op": "replace",
                    "path": _resource_path(gi, fi, ri, "nominalQuota"),
                    "value": desired.agent_nominal_cpu,
                }
            )
    return patch if len(patch) > 1 else []


def inference_patch(
    cq: dict[str, Any], desired: ClusterQueueDesired
) -> list[dict[str, Any]]:
    test = _test_op(cq)
    if not test:
        return []
    located = _find_lending(cq)
    if located is None:
        return []
    gi, fi, ri, resource = located
    if resource.get("lendingLimit") == desired.inference_lending_limit:
        return []
    op = "replace" if "lendingLimit" in resource else "add"
    return [
        *test,
        {
            "op": op,
            "path": _resource_path(gi, fi, ri, "lendingLimit"),
            "value": desired.inference_lending_limit,
        },
    ]


class KueueReconciler:
    def __init__(
        self,
        client: ClusterQueueClient,
        settings: TidalSettings,
        *,
        agent_cq: str = AGENT_CQ,
        inference_cq: str = INFERENCE_CQ,
        lock: CqLock | None = None,
        max_retries: int = DEFAULT_MAX_RETRIES,
        retry_base_s: float = DEFAULT_RETRY_BASE_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        jitter: Callable[[], float] = random.random,
        metrics: object | None = None,
    ) -> None:
        self._client = client
        self._settings = settings
        self._agent_cq = agent_cq
        self._inference_cq = inference_cq
        self._lock = lock
        self._max_retries = max(1, max_retries)
        self._retry_base_s = retry_base_s
        self._sleep = sleep
        self._jitter = jitter
        self._metrics = metrics
        self._applied: ClusterQueueDesired | None = None

    @property
    def applied(self) -> ClusterQueueDesired | None:
        return self._applied

    def desired(
        self, decision: WindowDecision, now: object | None = None
    ) -> ClusterQueueDesired:
        return desired_cluster_queue(
            decision,
            night_cpu=self._settings.night_cpu_quota,
            lend_limit=self._settings.inference_lending_limit,
            now=now,  # type: ignore[arg-type]
        )

    async def reconcile(self, desired: ClusterQueueDesired, *, fence: int) -> bool:
        if self._lock is not None and not await self._lock.acquire():
            self._notify("cq_patch", "locked")
            logger.info("cluster queue patch lock busy", extra={"fence": fence})
            return False
        try:
            return await self._reconcile_attempts(desired, fence)
        finally:
            if self._lock is not None:
                await self._lock.release()

    async def _reconcile_attempts(
        self, desired: ClusterQueueDesired, fence: int
    ) -> bool:
        for attempt in range(self._max_retries):
            try:
                agent = await self._client.get(self._agent_cq)
                inference = await self._client.get(self._inference_cq)
                patches = [
                    (self._agent_cq, agent_patch(agent, desired)),
                    (self._inference_cq, inference_patch(inference, desired)),
                ]
                applied = False
                for name, patch in patches:
                    if patch:
                        await self._client.patch(name, patch)
                        applied = True
                self._applied = desired
                self._notify("cq_patch", "applied" if applied else "noop")
                return True
            except Conflict:
                if attempt >= self._max_retries - 1:
                    break
                await self._sleep(self._delay(attempt))
            except Exception:
                logger.exception("cluster queue reconcile failed", extra={"fence": fence})
                self._notify("cq_patch", "error")
                return False
        self._notify("cq_patch", "conflict")
        logger.error("cluster queue patch conflict exhausted", extra={"fence": fence})
        return False

    def _delay(self, attempt: int) -> float:
        return self._retry_base_s * float(2**attempt) * (1.0 + self._jitter())

    def _notify(self, name: str, *args: object) -> None:
        recorder = getattr(self._metrics, name, None)
        if recorder is not None:
            recorder(*args)


class CustomObjectsClusterQueueClient:
    """kubernetes_asyncio adapter; the only place importing the K8s SDK."""

    def __init__(self, api: object | None = None) -> None:
        self._api = api
        self._api_client: object | None = None

    async def _client(self) -> object:
        if self._api is None:
            from kubernetes_asyncio import client as k8s_client

            self._api_client = k8s_client.ApiClient()
            self._api = k8s_client.CustomObjectsApi(self._api_client)
        return self._api

    async def get(self, name: str) -> dict[str, Any]:
        api = await self._client()
        try:
            return await api.get_cluster_custom_object(  # type: ignore[attr-defined]
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                plural="clusterqueues",
                name=name,
            )
        except Exception as exc:
            from kubernetes_asyncio.client import ApiException

            if isinstance(exc, ApiException) and exc.status == 409:
                raise Conflict(f"cluster queue {name} conflict") from exc
            raise

    async def patch(self, name: str, patch: list[dict[str, Any]]) -> dict[str, Any]:
        api = await self._client()
        try:
            return await api.patch_cluster_custom_object(  # type: ignore[attr-defined]
                group=KUEUE_GROUP,
                version=KUEUE_VERSION,
                plural="clusterqueues",
                name=name,
                body=patch,
                _content_type="application/json-patch+json",
            )
        except Exception as exc:
            from kubernetes_asyncio.client import ApiException

            if isinstance(exc, ApiException) and exc.status == 409:
                raise Conflict(f"cluster queue {name} conflict") from exc
            raise

    async def close(self) -> None:
        if self._api_client is not None:
            await self._api_client.close()  # type: ignore[attr-defined]
            self._api_client = None