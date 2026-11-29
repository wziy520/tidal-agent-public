"""Thin kubernetes_asyncio gateway (SSA, watch, targeted Pod reads).

The gateway is the only place in the runner that imports Kubernetes types.
Tests inject :class:`FakeK8sGateway` instead, so every other module stays pure.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from tidal.errors import Conflict, ForbiddenError, NotFound, TidalError, UpstreamError

MANAGED_LABEL_SELECTOR = "tidal.io/managed-by=tidal"
RESOURCE_API: dict[str, tuple[str, str]] = {
    "Namespace": ("v1", "namespaces"),
    "ResourceQuota": ("v1", "resourcequotas"),
    "LimitRange": ("v1", "limitranges"),
    "NetworkPolicy": ("networking.k8s.io/v1", "networkpolicies"),
    "ServiceAccount": ("v1", "serviceaccounts"),
    "Role": ("rbac.authorization.k8s.io/v1", "roles"),
    "RoleBinding": ("rbac.authorization.k8s.io/v1", "rolebindings"),
    "ConfigMap": ("v1", "configmaps"),
    "Job": ("batch/v1", "jobs"),
    "LocalQueue": ("kueue.x-k8s.io/v1beta2", "localqueues"),
}


def _base_path(api_version: str) -> str:
    if api_version == "v1":
        return "/api/v1"
    group, _, version = api_version.partition("/")
    return f"/apis/{group}/{version}"


def collection_path(kind: str, namespace: str) -> str:
    try:
        api_version, plural = RESOURCE_API[kind]
    except KeyError as exc:
        raise UpstreamError(f"unsupported kind: {kind}") from exc
    base = _base_path(api_version)
    if namespace:
        return f"{base}/namespaces/{namespace}/{plural}"
    return f"{base}/{plural}"


def object_path(obj: dict[str, Any]) -> str:
    """Build the collection REST path for any rendered object."""

    api_version = str(obj["apiVersion"])
    plural = RESOURCE_API.get(str(obj["kind"]), (api_version, ""))[1]
    if not plural:
        raise UpstreamError(f"unsupported kind: {obj['kind']}")
    namespace = obj.get("metadata", {}).get("namespace")
    base = _base_path(api_version)
    if namespace:
        return f"{base}/namespaces/{namespace}/{plural}"
    return f"{base}/{plural}"


def named_object_path(obj: dict[str, Any]) -> str:
    """Build the named REST path required by server-side apply.

    The Kubernetes API rejects ``PATCH`` on a collection (405); SSA must target
    ``.../<plural>/<name>``.
    """

    name = str(obj.get("metadata", {}).get("name") or "").strip()
    if not name:
        raise UpstreamError("object name is required for server-side apply")
    return f"{object_path(obj)}/{name}"


def response_payload(response: Any) -> dict[str, Any]:
    """Unwrap ``call_api`` results (dict or ``(data, status, headers)``)."""

    if isinstance(response, tuple):
        response = response[0]
    if response is None:
        return {}
    if isinstance(response, (bytes, bytearray)):
        return json.loads(response)
    if hasattr(response, "to_dict"):
        return response.to_dict()
    return response


def translate_api_error(exc: Exception) -> TidalError:
    status = getattr(exc, "status", None)
    if status == 404:
        return NotFound(str(exc))
    if status == 409:
        return Conflict(str(exc))
    if status == 403:
        return ForbiddenError(str(exc))
    return UpstreamError(str(exc))


class KubernetesGateway:
    def __init__(
        self,
        *,
        in_cluster: bool = True,
        kubeconfig: str | None = None,
        read_timeout_s: float = 10.0,
        write_timeout_s: float = 15.0,
    ) -> None:
        self._in_cluster = in_cluster
        self._kubeconfig = kubeconfig
        self._read_timeout_s = read_timeout_s
        self._write_timeout_s = write_timeout_s
        self._api: Any = None
        self._batch: Any = None
        self._core: Any = None
        self._node: Any = None
        self._lock = asyncio.Lock()

    async def _ensure_client(self) -> None:
        if self._api is not None:
            return
        async with self._lock:
            if self._api is not None:
                return
            from kubernetes_asyncio import client, config

            if self._in_cluster:
                config.load_incluster_config()
            else:
                await config.load_kube_config(config_file=self._kubeconfig)
            configuration = client.Configuration.get_default_copy()
            configuration.connection_pool_maxsize = 20
            self._api = client.ApiClient(configuration)
            self._batch = client.BatchV1Api(self._api)
            self._core = client.CoreV1Api(self._api)
            self._node = client.NodeV1Api(self._api)

    async def close(self) -> None:
        if self._api is not None:
            await self._api.close()
            self._api = None

    @staticmethod
    def _serialize(api: Any, value: Any) -> Any:
        return api.sanitize_for_serialization(value)

    async def _call(self, client_name: str, method_name: str, *args: Any, **kwargs: Any) -> Any:
        """Ensure the client exists before resolving the bound API method.

        The previous implementation evaluated ``self._ensure_batch()`` as an
        argument *before* ``_call`` could initialise the client, so the first
        call after a cold start always raised ``client is not initialised``.
        """

        await self._ensure_client()
        client = {
            "batch": self._batch,
            "core": self._core,
            "node": self._node,
        }[client_name]
        try:
            return await getattr(client, method_name)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise translate_api_error(exc) from exc

    async def server_side_apply(
        self, obj: dict[str, Any], field_manager: str = "tidal-runner"
    ) -> dict[str, Any]:
        await self._ensure_client()
        path = named_object_path(obj)
        try:
            response = await self._api.call_api(
                path,
                "PATCH",
                header_params={
                    "Content-Type": "application/apply-patch+yaml",
                    "Accept": "application/json",
                },
                body=obj,
                query_params=[("fieldManager", field_manager), ("force", "true")],
                response_types_map={200: "object", 201: "object", 202: "object"},
                _request_timeout=self._write_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            raise translate_api_error(exc) from exc
        return response_payload(response)

    async def get_job(self, namespace: str, name: str) -> dict[str, Any] | None:
        try:
            job = await self._call(
                "batch",
                "read_namespaced_job",
                name,
                namespace,
                _request_timeout=self._read_timeout_s,
            )
        except NotFound:
            return None
        return self._serialize(self._api, job)

    def _ensure_batch(self) -> Any:
        if self._batch is None:
            raise UpstreamError("kubernetes client is not initialised")
        return self._batch

    async def delete_job(
        self, namespace: str, name: str, propagation: str = "Background"
    ) -> None:
        await self._call(
            "batch",
            "delete_namespaced_job",
            name,
            namespace,
            propagation_policy=propagation,
            _request_timeout=self._write_timeout_s,
        )

    async def annotate_job(
        self, namespace: str, name: str, annotations: dict[str, str]
    ) -> None:
        await self._call(
            "batch",
            "patch_namespaced_job",
            name,
            namespace,
            {"metadata": {"annotations": annotations}},
            _request_timeout=self._write_timeout_s,
        )

    async def list_pods_by_job(
        self, namespace: str, job_name: str
    ) -> list[dict[str, Any]]:
        pod_list = await self._call(
            "core",
            "list_namespaced_pod",
            namespace,
            label_selector=f"job-name={job_name}",
            _request_timeout=self._read_timeout_s,
        )
        return [self._serialize(self._api, pod) for pod in pod_list.items]

    def _ensure_core(self) -> Any:
        if self._core is None:
            raise UpstreamError("kubernetes client is not initialised")
        return self._core

    async def delete_pod(
        self, namespace: str, name: str, grace_period_s: int
    ) -> None:
        await self._call(
            "core",
            "delete_namespaced_pod",
            name,
            namespace,
            grace_period_seconds=grace_period_s,
            _request_timeout=self._write_timeout_s,
        )

    async def runtimeclass_exists(self, name: str) -> bool:
        try:
            await self._call("node", "read_runtime_class", name)
        except NotFound:
            return False
        return True

    def _ensure_node(self) -> Any:
        if self._node is None:
            raise UpstreamError("kubernetes client is not initialised")
        return self._node

    async def count_nodes(self, label_selector: str) -> int:
        nodes = await self._call(
            "core",
            "list_node",
            label_selector=label_selector,
            _request_timeout=self._read_timeout_s,
        )
        return len(nodes.items)

    async def get_object(
        self, api_version: str, kind: str, namespace: str, name: str
    ) -> dict[str, Any] | None:
        await self._ensure_client()
        obj = {"apiVersion": api_version, "kind": kind}
        path = object_path({**obj, "metadata": {"namespace": namespace or None}})
        try:
            response = await self._api.call_api(
                f"{path}/{name}",
                "GET",
                header_params={"Accept": "application/json"},
                response_types_map={200: "object", 201: "object", 202: "object"},
                _request_timeout=self._read_timeout_s,
            )
        except NotFound:
            return None
        except Exception as exc:  # noqa: BLE001
            mapped = translate_api_error(exc)
            if isinstance(mapped, NotFound):
                return None
            raise mapped from exc
        return response_payload(response)

    async def list_managed(self, namespace: str) -> list[dict[str, Any]]:
        await self._ensure_client()
        found: list[dict[str, Any]] = []
        for kind in RESOURCE_API:
            if kind == "Namespace":
                continue
            path = collection_path(kind, namespace)
            try:
                response = await self._api.call_api(
                    path,
                    "GET",
                    query_params=[("labelSelector", MANAGED_LABEL_SELECTOR)],
                    header_params={"Accept": "application/json"},
                    response_types_map={200: "object", 201: "object", 202: "object"},
                    _request_timeout=self._read_timeout_s,
                )
            except Exception as exc:  # noqa: BLE001
                mapped = translate_api_error(exc)
                if isinstance(mapped, NotFound):
                    continue
                raise mapped from exc
            payload = response_payload(response)
            found.extend(payload.get("items", []))
        return found

    async def delete_object(self, obj: dict[str, Any]) -> None:
        await self._ensure_client()
        try:
            await self._api.call_api(
                f"{object_path(obj)}/{obj['metadata']['name']}",
                "DELETE",
                response_types_map={200: "object", 201: "object", 202: "object"},
                _request_timeout=self._write_timeout_s,
            )
        except Exception as exc:  # noqa: BLE001
            raise translate_api_error(exc) from exc

    async def stream_job_events(
        self, resource_version: str | None = None, timeout_seconds: int = 300
    ):
        await self._ensure_client()
        from kubernetes_asyncio import watch

        batch = self._ensure_batch()
        kwargs: dict[str, Any] = {
            "label_selector": MANAGED_LABEL_SELECTOR,
            "timeout_seconds": timeout_seconds,
        }
        if resource_version:
            kwargs["resource_version"] = resource_version
        async with watch.Watch().stream(
            batch.list_job_for_all_namespaces, **kwargs
        ) as stream:
            async for event in stream:
                yield event