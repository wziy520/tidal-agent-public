"""PLM/MES/QMS manufacturing connectors: roundtrips, pinning, audit, safety."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from services.mcpgateway.connectors.base import (
    RecordingAuditSink,
    StaticCredentialProvider,
)
from services.mcpgateway.connectors.catalog import ConnectorConfig, build_connectors
from services.mcpgateway.connectors.mes import build_mes_connector
from services.mcpgateway.connectors.plm import build_plm_connector
from services.mcpgateway.connectors.qms import build_qms_connector

from .test_connectors import HEADERS, Upstream, _call, _client, _err, _ok


class FailingAudit:
    async def record(self, entry: dict[str, Any]) -> None:  # noqa: ARG002
        raise RuntimeError("audit backend down")


def _provider() -> StaticCredentialProvider:
    return StaticCredentialProvider(
        {
            ("plm", "tenant-1"): {"Authorization": "Bearer plm-secret"},
            ("mes", "tenant-1"): {"Authorization": "Bearer mes-secret"},
            ("qms", "tenant-1"): {"Authorization": "Bearer qms-secret"},
        }
    )


def _json(payload: Any) -> httpx.Response:
    return httpx.Response(200, json=payload)


def _rpc_err(payload: dict[str, Any]) -> dict[str, Any]:
    assert "error" in payload, payload
    return payload["error"]


def _plm(upstream: Upstream, **overrides: Any):
    return build_plm_connector(
        server_name="plm",
        base_url="https://plm.example.com",
        credentials=_provider(),
        transport=upstream.transport,
        **overrides,
    )


def _mes(upstream: Upstream, **overrides: Any):
    return build_mes_connector(
        server_name="mes",
        base_url="https://mes.example.com",
        credentials=_provider(),
        transport=upstream.transport,
        **overrides,
    )


def _qms(upstream: Upstream, **overrides: Any):
    return build_qms_connector(
        server_name="qms",
        base_url="https://qms.example.com",
        credentials=_provider(),
        transport=upstream.transport,
        **overrides,
    )


def test_catalog_builds_manufacturing_connectors() -> None:
    configs = {
        name: ConnectorConfig(
            server_name=name,
            base_url=f"https://{name}.example.com",
            kind=name,
        )
        for name in ("plm", "mes", "qms")
    }
    built = build_connectors(configs, credentials=_provider())
    assert set(built) == {"plm", "mes", "qms"}
    assert "plm.get_bom" in built["plm"]._tools  # noqa: SLF001
    assert "mes.list_work_orders" in built["mes"]._tools  # noqa: SLF001
    assert "qms.get_inspection" in built["qms"]._tools  # noqa: SLF001


async def test_plm_item_bom_document_roundtrip_and_pinning() -> None:
    upstream = Upstream(
        {
            "/api/v1/items/MAT-1": lambda request: _json(
                {"item_id": "MAT-1", "item_no": "1001", "name": "Battery", "revision": "A"}
            ),
            "/api/v1/items": lambda request: _json(
                {"items": [{"item_id": "MAT-1", "item_no": "1001", "name": "Battery"}]}
            ),
            "/api/v1/boms/BOM-1": lambda request: _json(
                {
                    "bom_id": "BOM-1",
                    "product_id": "P-1",
                    "revision": "A",
                    "items": [
                        {"item_no": "1", "item_id": "MAT-1", "qty": 2},
                        {"item_no": "2", "item_id": "MAT-2", "qty": 1},
                        {"item_no": "3", "item_id": "MAT-3", "qty": 4},
                    ],
                }
            ),
            "/api/v1/documents/DOC-1": lambda request: _json(
                {"document_id": "DOC-1", "title": "Drawing", "content": "x" * 2048}
            ),
        }
    )
    connector = _plm(upstream)
    async with _client(connector) as client:
        listed = _ok(
            await _call(client, "plm", "plm.get_item", {"item_no": "1001"})
        )
        assert listed["items"][0]["item_id"] == "MAT-1"
        detail = _ok(
            await _call(client, "plm", "plm.get_item", {"item_id": "MAT-1"})
        )
        assert detail["name"] == "Battery"
        both = _err(
            await _call(
                client, "plm", "plm.get_item", {"item_id": "MAT-1", "item_no": "1001"}
            )
        )
        assert both["code"] == "INVALID_ARGUMENT"
        bom = _ok(
            await _call(
                client, "plm", "plm.get_bom", {"bom_id": "BOM-1", "limit": 2}
            )
        )
        assert len(bom["items"]) == 2 and bom["truncated"] is True
        assert bom["total"] == 3
        document = _ok(
            await _call(
                client,
                "plm",
                "plm.get_document",
                {"document_id": "DOC-1", "max_bytes": 1024},
            )
        )
        assert document["truncated"] is True
        assert len(document["content"]) == 1024
        tools = await _list(client, "plm")
        assert tools["result"]["tools"]
        uids = {
            tool["name"]: tool["_meta"]["tidal"]["tool_uid"]
            for tool in tools["result"]["tools"]
        }
        assert uids["plm.get_bom"] == connector.tool_uid("plm.get_bom")
        assert all(
            tool["_meta"]["tidal"]["read_only"] is True
            for tool in tools["result"]["tools"]
        )
        tampered = _rpc_err(
            await _call(
                client,
                "plm",
                "plm.get_bom",
                {"bom_id": "BOM-1"},
                tool_uid_header="deadbeef",
            )
        )
        assert tampered["code"] == -32004
    upstream_auth = [
        request.headers.get("authorization") for request in upstream.requests
    ]
    assert upstream_auth and all(value == "Bearer plm-secret" for value in upstream_auth)
    assert all(
        request.headers.get("x-tidal-uid") is None for request in upstream.requests
    )


async def test_plm_pinned_uid_mismatch_is_rejected() -> None:
    upstream = Upstream({"/api/v1/boms/BOM-1": lambda request: _json({"items": []})})
    connector = _plm(upstream, pinned_uids={"plm.get_bom": "wrong-uid"})
    async with _client(connector) as client:
        payload = _rpc_err(
            await _call(client, "plm", "plm.get_bom", {"bom_id": "BOM-1"})
        )
    assert payload["code"] == -32004
    assert upstream.requests == []


async def test_mes_work_orders_process_and_trace_roundtrip() -> None:
    upstream = Upstream(
        {
            "/api/v1/work-orders/WO-9/process-params": lambda request: _json(
                {"items": [{"process_id": "OP-10", "param": "torque", "value": 12.5}]}
            ),
            "/api/v1/work-orders/WO-9": lambda request: _json(
                {"work_order_id": "WO-9", "line": "L1", "status": "in_progress"}
            ),
            "/api/v1/work-orders": lambda request: _json(
                {
                    "items": [
                        {"work_order_id": "WO-9", "line": "L1", "status": "in_progress"},
                        {"work_order_id": "WO-10", "line": "L1", "status": "planned"},
                    ],
                    "total": 2,
                }
            ),
            "/api/v1/trace": lambda request: _json(
                {
                    "serial": "VIN-1",
                    "items": [
                        {"station": "S1", "work_order_id": "WO-9", "ts": "2026-11-20T10:00:00Z"}
                    ],
                }
            ),
        }
    )
    connector = _mes(upstream)
    async with _client(connector) as client:
        orders = _ok(
            await _call(
                client,
                "mes",
                "mes.list_work_orders",
                {"line": "L1", "status": "in_progress", "limit": 1},
            )
        )
        assert len(orders["items"]) == 1 and orders["truncated"] is True
        order = _ok(await _call(client, "mes", "mes.get_work_order", {"work_order_id": "WO-9"}))
        assert order["line"] == "L1"
        params = _ok(
            await _call(
                client,
                "mes",
                "mes.get_process_params",
                {"work_order_id": "WO-9", "process_id": "OP-10"},
            )
        )
        assert params["items"][0]["process_id"] == "OP-10"
        trace = _ok(
            await _call(client, "mes", "mes.query_trace", {"serial": "VIN-1"})
        )
        assert trace["items"][0]["station"] == "S1"
        tools = await _list(client, "mes")
        assert {tool["name"] for tool in tools["result"]["tools"]} == {
            "mes.list_work_orders",
            "mes.get_work_order",
            "mes.get_process_params",
            "mes.query_trace",
        }


async def test_qms_inspection_nonconformance_8d_and_ppap_roundtrip() -> None:
    upstream = Upstream(
        {
            "/api/v1/inspections/INS-1": lambda request: _json(
                {"inspection_id": "INS-1", "result": "fail", "defects": 2}
            ),
            "/api/v1/nonconformances": lambda request: _json(
                {
                    "items": [
                        {"ncr_id": "NCR-1", "severity": "major", "status": "open"},
                        {"ncr_id": "NCR-2", "severity": "minor", "status": "closed"},
                    ]
                }
            ),
            "/api/v1/8d/8D-1": lambda request: _json(
                {"report_id": "8D-1", "step": "D4", "root_cause": "supplier"}
            ),
            "/api/v1/ppap": lambda request: _json(
                {"part_id": "P-1", "level": 3, "complete": False, "missing": ["msa"]}
            ),
        }
    )
    connector = _qms(upstream)
    async with _client(connector) as client:
        inspection = _ok(
            await _call(
                client, "qms", "qms.get_inspection", {"inspection_id": "INS-1"}
            )
        )
        assert inspection["result"] == "fail"
        ncrs = _ok(
            await _call(
                client,
                "qms",
                "qms.list_nonconformances",
                {"severity": "major", "limit": 1},
            )
        )
        assert ncrs["items"][0]["ncr_id"] == "NCR-1" and ncrs["truncated"] is True
        eight_d = _ok(
            await _call(client, "qms", "qms.get_8d", {"report_id": "8D-1"})
        )
        assert eight_d["root_cause"] == "supplier"
        ppap = _ok(
            await _call(client, "qms", "qms.get_ppap", {"part_id": "P-1"})
        )
        assert ppap["missing"] == ["msa"]
        tools = await _list(client, "qms")
        assert {tool["name"] for tool in tools["result"]["tools"]} == {
            "qms.get_inspection",
            "qms.list_nonconformances",
            "qms.get_8d",
            "qms.get_ppap",
        }


async def test_audit_failure_closes_manufacturing_tool_call() -> None:
    upstream = Upstream({"/api/v1/boms/BOM-1": lambda request: _json({"items": []})})
    connector = _plm(upstream, audit=FailingAudit())
    async with _client(connector) as client:
        payload = _err(
            await _call(client, "plm", "plm.get_bom", {"bom_id": "BOM-1"})
        )
    assert payload["code"] == "AUDIT_UNAVAILABLE"
    assert upstream.requests == []


async def test_audit_records_allowed_and_upstream_errors() -> None:
    audit = RecordingAuditSink()
    upstream = Upstream(
        {
            "/api/v1/boms/BAD": lambda request: httpx.Response(500, json={"error": "x"}),
            "/api/v1/boms/BOM-1": lambda request: _json({"items": [{"item_no": "1"}]}),
        }
    )
    connector = _plm(upstream, audit=audit)
    async with _client(connector) as client:
        allowed = _ok(
            await _call(client, "plm", "plm.get_bom", {"bom_id": "BOM-1"})
        )
        assert allowed["bom_id"] == "BOM-1"
        failed = _err(await _call(client, "plm", "plm.get_bom", {"bom_id": "BAD"}))
        assert failed["code"] == "UPSTREAM_UNAVAILABLE"
    decisions = [entry["decision"] for entry in audit.entries]
    assert decisions == ["started", "allowed", "started", "error"]
    assert audit.entries[1]["tool_uid"] == connector.tool_uid("plm.get_bom")
    assert audit.entries[3]["error_code"] == "UPSTREAM_UNAVAILABLE"


async def test_manufacturing_argument_validation_and_unknown_tool() -> None:
    upstream = Upstream({})
    connector = _plm(upstream)
    async with _client(connector) as client:
        missing = _rpc_err(await _call(client, "plm", "plm.get_item", {}))
        assert missing["code"] == -32602
        bad_limit = await client.post(
            "/mcp/plm",
            headers={**HEADERS, "mcp-method": "tools/call", "mcp-name": "plm.get_bom"},
            json={
                "jsonrpc": "2.0",
                "id": "r1",
                "method": "tools/call",
                "params": {
                    "name": "plm.get_bom",
                    "arguments": {"bom_id": "BOM-1", "limit": 0},
                },
            },
        )
        body = bad_limit.json()
        assert body["error"]["code"] == -32602
        unknown = await _call(client, "plm", "plm.delete_everything", {})
        assert unknown["error"]["code"] == -32602


async def test_every_manufacturing_tool_has_stable_uid_and_read_only_level() -> None:
    upstream = Upstream({})
    for builder in (_plm, _mes, _qms):
        connector = builder(upstream)
        docs = connector.tools_doc()
        assert docs
        for doc in docs:
            meta = doc["_meta"]["tidal"]
            assert meta["tool_uid"] == connector.tool_uid(doc["name"])
            assert meta["level"] == "L1"
            assert meta["read_only"] is True
            assert doc["inputSchema"]["additionalProperties"] is False


def test_manufacturing_catalog_rejects_unknown_kind() -> None:
    with pytest.raises(ValueError):
        build_connectors(
            {"x": ConnectorConfig("x", "https://example.com", "unknown")},
            credentials=_provider(),
        )


async def test_mes_invalid_json_payload_is_classified() -> None:
    upstream = Upstream(
        {"/api/v1/work-orders": lambda request: httpx.Response(200, content=b"not-json")}
    )
    connector = _mes(upstream)
    async with _client(connector) as client:
        payload = _err(
            await _call(client, "mes", "mes.list_work_orders", {})
        )
    assert payload["code"] == "UPSTREAM_INVALID_JSON"


async def test_qms_non_list_payload_is_rejected() -> None:
    upstream = Upstream(
        {"/api/v1/nonconformances": lambda request: _json({"unexpected": []})}
    )
    connector = _qms(upstream)
    async with _client(connector) as client:
        payload = _err(
            await _call(client, "qms", "qms.list_nonconformances", {})
        )
    assert payload["code"] == "UPSTREAM_INVALID_JSON"


async def test_plm_list_ecn_roundtrip() -> None:
    upstream = Upstream(
        {
            "/api/v1/ecns": lambda request: _json(
                {
                    "items": [
                        {"ecn_id": "ECN-1", "status": "open", "product_id": "P-1"}
                    ]
                }
            )
        }
    )
    connector = _plm(upstream)
    async with _client(connector) as client:
        payload = _ok(
            await _call(
                client, "plm", "plm.list_ecn", {"product_id": "P-1", "limit": 5}
            )
        )
    assert payload["items"][0]["ecn_id"] == "ECN-1"
    assert payload["truncated"] is False


async def test_qms_upstream_invalid_json_and_unknown_tool_name_header() -> None:
    upstream = Upstream(
        {"/api/v1/inspections/INS-1": lambda request: httpx.Response(200, content=b"[")}
    )
    connector = _qms(upstream)
    async with _client(connector) as client:
        payload = _err(
            await _call(
                client, "qms", "qms.get_inspection", {"inspection_id": "INS-1"}
            )
        )
        assert payload["code"] == "UPSTREAM_INVALID_JSON"
        mismatch = await client.post(
            "/mcp/qms",
            headers={**HEADERS, "mcp-method": "tools/call", "mcp-name": "other"},
            json={
                "jsonrpc": "2.0",
                "id": "r1",
                "method": "tools/call",
                "params": {"name": "qms.get_inspection", "arguments": {}},
            },
        )
        assert mismatch.json()["error"]["code"] == -32600


async def test_mes_trace_requires_serial_and_bounds_limit() -> None:
    upstream = Upstream({})
    connector = _mes(upstream)
    async with _client(connector) as client:
        missing = _rpc_err(await _call(client, "mes", "mes.query_trace", {}))
        assert missing["code"] == -32602
        too_long = _rpc_err(
            await _call(client, "mes", "mes.query_trace", {"serial": "x" * 200})
        )
        assert too_long["code"] == -32602
    assert json.dumps(connector.tools_doc())


async def _list(client: httpx.AsyncClient, server: str) -> dict[str, Any]:
    response = await client.post(
        f"/mcp/{server}",
        headers={**HEADERS, "mcp-method": "tools/list"},
        json={"jsonrpc": "2.0", "id": "r1", "method": "tools/list"},
    )
    assert response.status_code == 200, response.text
    return response.json()