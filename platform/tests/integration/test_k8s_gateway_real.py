"""Real Kubernetes gateway smoke (skipped unless TIDAL_TEST_K8S=1).

Reproduces the three defects recorded in ``plans/reviews/infra-verification``:
cold-start ordering, ``call_api`` signature and SSA collection-path PATCH.
"""

from __future__ import annotations

import os
import uuid

import pytest

from services.runner.gateway import KubernetesGateway

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        os.environ.get("TIDAL_TEST_K8S") != "1",
        reason="TIDAL_TEST_K8S=1 is not configured",
    ),
]

NAMESPACE = os.environ.get("TIDAL_TEST_K8S_NAMESPACE", "tidal-e2e")


async def test_cold_start_reads_and_named_ssa_against_real_api() -> None:
    gateway = KubernetesGateway(in_cluster=False, read_timeout_s=10, write_timeout_s=10)
    name = f"gateway-it-{uuid.uuid4().hex[:8]}"
    obj = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": name,
            "namespace": NAMESPACE,
            "labels": {"tidal.io/managed-by": "tidal"},
        },
        "data": {"ok": "true"},
    }
    try:
        # Cold start: these calls used to raise before the client was initialised.
        assert await gateway.get_job(NAMESPACE, f"missing-{name}") is None
        assert await gateway.count_nodes("tidal.io/agent-allowed=true") >= 0
        assert isinstance(await gateway.runtimeclass_exists("gvisor"), bool)

        applied = await gateway.server_side_apply(obj, field_manager="tidal-runner")
        assert applied["metadata"]["name"] == name
        fetched = await gateway.get_object("v1", "ConfigMap", NAMESPACE, name)
        assert fetched["data"]["ok"] == "true"

        # Repeat SSA must be idempotent, not 405 on the collection path.
        again = await gateway.server_side_apply(obj, field_manager="tidal-runner")
        assert again["metadata"]["name"] == name
        assert any(
            item.get("metadata", {}).get("name") == name
            for item in await gateway.list_managed(NAMESPACE)
        )
    finally:
        try:
            await gateway.delete_object(obj)
        finally:
            await gateway.close()