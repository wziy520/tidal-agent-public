"""Gateway path mapping, error translation and RunnerSettings wiring."""

from __future__ import annotations

import pytest

from services.runner.config import RunnerSettings
from services.runner.gateway import (
    KubernetesGateway,
    named_object_path,
    object_path,
    translate_api_error,
)
from tidal.errors import Conflict, ForbiddenError, NotFound, UpstreamError, ValidationError


class _ApiError(Exception):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"status {status}")


def _object(api_version: str, kind: str, namespace: str | None = None) -> dict:
    metadata = {"name": "x"}
    if namespace:
        metadata["namespace"] = namespace
    return {"apiVersion": api_version, "kind": kind, "metadata": metadata}


def test_object_path_namespaced_job() -> None:
    assert object_path(_object("batch/v1", "Job", "tidal-u-1")) == (
        "/apis/batch/v1/namespaces/tidal-u-1/jobs"
    )


def test_object_path_cluster_namespace() -> None:
    assert object_path(_object("v1", "Namespace")) == "/api/v1/namespaces"


def test_object_path_networkpolicy() -> None:
    assert object_path(_object("networking.k8s.io/v1", "NetworkPolicy", "ns")) == (
        "/apis/networking.k8s.io/v1/namespaces/ns/networkpolicies"
    )


def test_object_path_local_queue() -> None:
    assert object_path(
        _object("kueue.x-k8s.io/v1beta2", "LocalQueue", "ns")
    ) == "/apis/kueue.x-k8s.io/v1beta2/namespaces/ns/localqueues"


def test_object_path_unsupported() -> None:
    with pytest.raises(UpstreamError):
        object_path(_object("v1", "PodDisruptionBudget"))


def test_named_object_path_appends_resource_name() -> None:
    assert named_object_path(_object("batch/v1", "Job", "ns")) == (
        "/apis/batch/v1/namespaces/ns/jobs/x"
    )


def test_named_object_path_requires_name() -> None:
    with pytest.raises(UpstreamError):
        named_object_path({"apiVersion": "v1", "kind": "ConfigMap", "metadata": {}})


class _Batch:
    def __init__(self) -> None:
        self.read_calls: list[tuple] = []

    async def read_namespaced_job(self, name, namespace, **_kwargs):
        self.read_calls.append((name, namespace))
        return {"metadata": {"name": name, "namespace": namespace}}


class _Core:
    def __init__(self) -> None:
        self.node_selector: str | None = None

    async def list_node(self, label_selector: str, **_kwargs):
        self.node_selector = label_selector

        class _Items:
            items = [object(), object()]

        return _Items()


class _Node:
    async def read_runtime_class(self, name):  # noqa: ARG002
        return object()


class _Api:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict]] = []

    async def call_api(self, path, method, **kwargs):
        self.calls.append((path, kwargs))
        return ({"metadata": {"name": "x"}}, 200, {})

    @staticmethod
    def sanitize_for_serialization(value):
        return value


def _cold_gateway(monkeypatch) -> KubernetesGateway:
    gateway = KubernetesGateway(in_cluster=False)
    api, batch, core, node = _Api(), _Batch(), _Core(), _Node()

    async def _ensure() -> None:
        gateway._api = api
        gateway._batch = batch
        gateway._core = core
        gateway._node = node

    monkeypatch.setattr(gateway, "_ensure_client", _ensure)
    return gateway


async def test_cold_start_reads_initialise_client_before_binding_method(monkeypatch) -> None:
    gateway = _cold_gateway(monkeypatch)
    job = await gateway.get_job("ns", "tidal-x")
    assert job["metadata"]["name"] == "tidal-x"
    assert gateway._batch.read_calls == [("tidal-x", "ns")]
    assert await gateway.runtimeclass_exists("gvisor") is True
    assert await gateway.count_nodes("tidal.io/agent-allowed=true") == 2
    assert gateway._core.node_selector == "tidal.io/agent-allowed=true"


async def test_server_side_apply_targets_named_resource(monkeypatch) -> None:
    gateway = _cold_gateway(monkeypatch)
    await gateway.server_side_apply(_object("batch/v1", "Job", "ns"))
    path, kwargs = gateway._api.calls[0]
    assert path == "/apis/batch/v1/namespaces/ns/jobs/x"
    assert kwargs["response_types_map"] == {200: "object", 201: "object", 202: "object"}
    assert "response_type" not in kwargs


async def test_get_object_uses_supported_call_api_arguments(monkeypatch) -> None:
    gateway = _cold_gateway(monkeypatch)
    result = await gateway.get_object("batch/v1", "Job", "ns", "x")
    assert result == {"metadata": {"name": "x"}}
    path, kwargs = gateway._api.calls[0]
    assert path == "/apis/batch/v1/namespaces/ns/jobs/x"
    assert kwargs["response_types_map"] == {200: "object", 201: "object", 202: "object"}


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (404, NotFound),
        (409, Conflict),
        (403, ForbiddenError),
        (500, UpstreamError),
        (None, UpstreamError),
    ],
)
def test_translate_api_error(status, error_type) -> None:
    assert isinstance(translate_api_error(_ApiError(status)), error_type)


async def test_gateway_close_without_client_is_noop() -> None:
    gateway = KubernetesGateway(in_cluster=False)
    await gateway.close()
    assert gateway._api is None


def test_render_config_requires_digest() -> None:
    with pytest.raises(ValidationError):
        RunnerSettings(image="registry/tidal:latest").render_config()


def test_render_config_maps_settings() -> None:
    settings = RunnerSettings(
        image="registry/tidal/runtime@sha256:" + "b" * 64,
        job_ttl_s=1234,
        drain_grace_s=99,
        kueue_enabled=False,
        object_store_tenant_prefix="orgs",
        image_pull_secrets="harbor-a,harbor-b",
        workspace_size_gi=64,
        ephemeral_storage_gi=32,
    )
    config = settings.render_config()
    assert config.image.endswith("b" * 64)
    assert config.job_ttl_s == 1234
    assert config.drain_grace_s == 99
    assert config.kueue_enabled is False
    assert config.object_store_tenant_prefix == "orgs"
    assert config.image_pull_secrets == ("harbor-a", "harbor-b")
    assert config.workspace_size_gi == 64
    assert config.ephemeral_storage_gi == 32
    assert settings.dev_auth_secret == ""