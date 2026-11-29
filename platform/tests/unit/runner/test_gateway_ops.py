"""kubernetes_asyncio gateway operations against fake API clients.

The existing gateway tests pin path mapping and the cold-start fix; these cover
the remaining CRUD, watch and error-translation branches without a cluster.
"""

from __future__ import annotations

import json

import pytest

from services.runner.gateway import (
    KubernetesGateway,
    collection_path,
    response_payload,
)
from tidal.errors import Conflict, ForbiddenError, UpstreamError


class ApiError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"status {status}")


class FakeApi:
    def __init__(self, response=None, error: Exception | None = None) -> None:
        self.response = response if response is not None else ({"items": []}, 200, {})
        self.error = error
        self.calls: list[tuple[str, str, dict]] = []

    async def call_api(self, path, method, **kwargs):
        self.calls.append((path, method, kwargs))
        if self.error is not None:
            raise self.error
        return self.response

    @staticmethod
    def sanitize_for_serialization(value):
        return value

    async def close(self) -> None:
        self.closed = True


class FakeBatch:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error
        self.calls: list[tuple] = []

    async def read_namespaced_job(self, name, namespace, **_kwargs):
        self.calls.append(("read", name, namespace))
        if self.error is not None:
            raise self.error
        return {"metadata": {"name": name, "namespace": namespace}}

    async def delete_namespaced_job(self, name, namespace, **kwargs):
        self.calls.append(("delete", name, namespace, kwargs))

    async def patch_namespaced_job(self, name, namespace, body, **kwargs):
        self.calls.append(("patch", name, namespace, body, kwargs))

    async def list_job_for_all_namespaces(self, **_kwargs):
        return []


class FakeCore:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def list_namespaced_pod(self, namespace, **kwargs):
        self.calls.append(("pods", namespace, kwargs))
        return type("Pods", (), {"items": [{"metadata": {"name": "p1"}}]})()

    async def delete_namespaced_pod(self, name, namespace, **kwargs):
        self.calls.append(("delete", name, namespace, kwargs))

    async def list_node(self, **kwargs):
        self.calls.append(("nodes", kwargs))
        return type("Nodes", (), {"items": [object(), object(), object()]})()


class FakeNode:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.error = error

    async def read_runtime_class(self, name):
        if self.error is not None:
            raise self.error
        return object()


def _gateway(
    *,
    api: FakeApi | None = None,
    batch: FakeBatch | None = None,
    core: FakeCore | None = None,
    node: FakeNode | None = None,
) -> KubernetesGateway:
    gateway = KubernetesGateway(in_cluster=False)
    gateway._api = api or FakeApi()
    gateway._batch = batch or FakeBatch()
    gateway._core = core or FakeCore()
    gateway._node = node or FakeNode()
    return gateway


def test_collection_path_namespaced_and_cluster() -> None:
    assert collection_path("Job", "ns") == "/apis/batch/v1/namespaces/ns/jobs"
    assert collection_path("Namespace", "") == "/api/v1/namespaces"
    with pytest.raises(UpstreamError):
        collection_path("PodDisruptionBudget", "ns")


def test_response_payload_unwraps_all_shapes() -> None:
    assert response_payload(({"a": 1}, 200, {})) == {"a": 1}
    assert response_payload(None) == {}
    assert response_payload(json.dumps({"b": 2}).encode()) == {"b": 2}
    assert response_payload({"c": 3}) == {"c": 3}

    class WithDict:
        def to_dict(self):
            return {"d": 4}

    assert response_payload(WithDict()) == {"d": 4}


@pytest.mark.asyncio
async def test_client_initialisation_and_close(monkeypatch) -> None:
    from kubernetes_asyncio import config as k8s_config

    async def fake_load(**_kwargs):
        return None

    monkeypatch.setattr(k8s_config, "load_kube_config", fake_load)
    gateway = KubernetesGateway(in_cluster=False, kubeconfig="/tmp/kubeconfig")
    await gateway._ensure_client()
    assert gateway._api is not None
    assert gateway._batch is not None
    assert gateway._core is not None
    assert gateway._node is not None
    await gateway._ensure_client()  # idempotent
    await gateway.close()
    assert gateway._api is None


@pytest.mark.asyncio
async def test_call_translates_api_errors() -> None:
    gateway = _gateway(batch=FakeBatch(error=ApiError(403)))
    with pytest.raises(ForbiddenError):
        await gateway.get_job("ns", "job")
    assert gateway._batch.calls == [("read", "job", "ns")]


@pytest.mark.asyncio
async def test_server_side_apply_success_and_conflict() -> None:
    gateway = _gateway(api=FakeApi(response=({"metadata": {"name": "job"}}, 200, {})))
    obj = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "job", "namespace": "ns"}}
    applied = await gateway.server_side_apply(obj)
    assert applied == {"metadata": {"name": "job"}}
    path, method, kwargs = gateway._api.calls[0]
    assert path.endswith("/jobs/job")
    assert method == "PATCH"
    assert kwargs["query_params"] == [("fieldManager", "tidal-runner"), ("force", "true")]

    failing = _gateway(api=FakeApi(error=ApiError(409)))
    with pytest.raises(Conflict):
        await failing.server_side_apply(obj)


@pytest.mark.asyncio
async def test_get_job_missing_returns_none() -> None:
    gateway = _gateway(batch=FakeBatch(error=ApiError(404)))
    assert await gateway.get_job("ns", "missing") is None


@pytest.mark.asyncio
async def test_job_pod_and_node_operations() -> None:
    api = FakeApi()
    batch = FakeBatch()
    core = FakeCore()
    gateway = _gateway(api=api, batch=batch, core=core)

    await gateway.delete_job("ns", "job", propagation="Foreground")
    assert batch.calls[-1][0] == "delete"
    assert batch.calls[-1][3]["propagation_policy"] == "Foreground"

    await gateway.annotate_job("ns", "job", {"tidal.io/drain": "yes"})
    assert batch.calls[-1][0] == "patch"
    assert batch.calls[-1][3]["metadata"]["annotations"]["tidal.io/drain"] == "yes"

    pods = await gateway.list_pods_by_job("ns", "job")
    assert pods == [{"metadata": {"name": "p1"}}]
    assert core.calls[-1][2]["label_selector"] == "job-name=job"

    await gateway.delete_pod("ns", "pod", 30)
    assert core.calls[-1][0] == "delete"
    assert core.calls[-1][3]["grace_period_seconds"] == 30

    assert await gateway.count_nodes("tidal.io/agent-allowed=true") == 3


@pytest.mark.asyncio
async def test_runtimeclass_exists_missing_returns_false() -> None:
    gateway = _gateway(node=FakeNode(error=ApiError(404)))
    assert await gateway.runtimeclass_exists("gvisor") is False


@pytest.mark.asyncio
async def test_uninitialised_clients_raise_upstream_errors() -> None:
    gateway = KubernetesGateway(in_cluster=False)

    with pytest.raises(UpstreamError):
        gateway._ensure_batch()
    with pytest.raises(UpstreamError):
        gateway._ensure_core()
    with pytest.raises(UpstreamError):
        gateway._ensure_node()


@pytest.mark.asyncio
async def test_get_object_maps_not_found_and_other_errors() -> None:
    missing = _gateway(api=FakeApi(error=ApiError(404)))
    assert await missing.get_object("batch/v1", "Job", "ns", "gone") is None

    failing = _gateway(api=FakeApi(error=ApiError(500)))
    with pytest.raises(UpstreamError):
        await failing.get_object("batch/v1", "Job", "ns", "boom")


@pytest.mark.asyncio
async def test_list_managed_skips_missing_kinds_and_collects_items() -> None:
    calls = {"n": 0}

    class MixedApi(FakeApi):
        async def call_api(self, path, method, **kwargs):
            calls["n"] += 1
            if "configmaps" in path:
                raise ApiError(404)
            return ({"items": [{"kind": "Job", "path": path}]}, 200, {})

    gateway = _gateway(api=MixedApi())
    found = await gateway.list_managed("ns")
    assert len(found) == 8  # 9 managed kinds minus the 404 configmaps
    assert all(item["kind"] == "Job" for item in found)
    assert calls["n"] == 9


@pytest.mark.asyncio
async def test_delete_object_success_and_error() -> None:
    gateway = _gateway(api=FakeApi())
    obj = {"apiVersion": "batch/v1", "kind": "Job", "metadata": {"name": "job", "namespace": "ns"}}
    await gateway.delete_object(obj)
    assert gateway._api.calls[-1][0].endswith("/jobs/job")
    assert gateway._api.calls[-1][1] == "DELETE"

    failing = _gateway(api=FakeApi(error=ApiError(409)))
    with pytest.raises(Conflict):
        await failing.delete_object(obj)


@pytest.mark.asyncio
async def test_stream_job_events_uses_watch_and_resource_version(monkeypatch) -> None:
    from kubernetes_asyncio import watch as k8s_watch

    seen: dict = {}

    class FakeStream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def __aiter__(self):
            async def _iterate():
                yield {"type": "ADDED"}

            return _iterate()

    class FakeWatch:
        def stream(self, fn, **kwargs):
            seen["fn"] = fn
            seen["kwargs"] = kwargs
            return FakeStream()

    monkeypatch.setattr(k8s_watch, "Watch", FakeWatch)
    gateway = _gateway(batch=FakeBatch())

    async def _ensure() -> None:
        return None

    monkeypatch.setattr(gateway, "_ensure_client", _ensure)
    events = [event async for event in gateway.stream_job_events(resource_version="7")]
    assert events == [{"type": "ADDED"}]
    assert seen["kwargs"]["resource_version"] == "7"
    assert seen["kwargs"]["label_selector"] == "tidal.io/managed-by=tidal"