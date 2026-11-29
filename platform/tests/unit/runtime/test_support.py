"""Support modules: settings, task loading, metrics, health, extract and ops."""

from __future__ import annotations

import http.client
import io
import json
import socket
import zipfile

import pytest
from tidal_runtime import metrics
from tidal_runtime.config import RuntimeSettings, read_task_token
from tidal_runtime.errors import FatalError
from tidal_runtime.exit_codes import EXIT_FATAL
from tidal_runtime.handlers.common import parse_jsonl
from tidal_runtime.handlers.data import ops
from tidal_runtime.handlers.doc.extract import extract_text, render_docx
from tidal_runtime.handlers.review import rules
from tidal_runtime.handlers.schemas import PARAMS_BY_TASK_TYPE
from tidal_runtime.health import HealthServer, HealthState, render_path
from tidal_runtime.main import run
from tidal_runtime.metrics import inc, observe, render, reset
from tidal_runtime.task import load_task_spec

from tests.unit.runtime.conftest import TASK_ID, make_spec, make_store
from tidal.models import TaskType


def test_settings_defaults_and_root_uri() -> None:
    settings = RuntimeSettings()
    assert settings.task_spec_path == "/etc/tidal/task.json"
    assert settings.checkpoint_root_uri("10086", TASK_ID) == (
        f"s3://tidal-artifacts/10086/{TASK_ID}/"
    )
    custom = RuntimeSettings(checkpoint_root="s3://bucket/custom")
    assert custom.checkpoint_root_uri("t", "x") == "s3://bucket/custom/"


def test_read_task_token(tmp_path) -> None:
    path = tmp_path / "token"
    path.write_text("  abc  \n")
    assert read_task_token(str(path)) == "abc"
    assert read_task_token(str(tmp_path / "missing")) is None
    path.write_text("   ")
    assert read_task_token(str(path)) is None


def test_load_task_spec(tmp_path) -> None:
    spec = make_spec(TaskType.DOC, {"template": "prd", "sources": []})
    path = tmp_path / "task.json"
    path.write_text(spec.model_dump_json())
    loaded = load_task_spec(path)
    assert loaded.id == spec.id
    assert loaded.compute_input_hash() == spec.compute_input_hash()
    path.write_text("{not json")
    with pytest.raises(FatalError):
        load_task_spec(path)


def test_params_index_covers_all_types() -> None:
    assert set(PARAMS_BY_TASK_TYPE) == {
        "code_dev",
        "code_eval",
        "review",
        "doc",
        "data",
    }


def test_metrics_render_and_reset() -> None:
    reset()
    inc("runtime_checkpoint_total", outcome="ok")
    observe("runtime_handler_duration_seconds", 1.5, handler="doc")
    text = render()
    assert "runtime_checkpoint_total" in text
    assert "runtime_handler_duration_seconds_sum" in text
    assert 'outcome="ok"' in text
    reset()
    assert "runtime_checkpoint_total 0" in render()


def test_health_server_serves_endpoints() -> None:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    state = HealthState(ready=True)
    server = HealthServer(state, lambda: "runtime_x 1\n", port, host="127.0.0.1")
    server.start()
    try:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        connection.request("GET", "/healthz")
        response = connection.getresponse()
        assert response.status == 200
        assert b"ok" in response.read()
        connection.request("GET", "/metrics")
        response = connection.getresponse()
        assert b"runtime_x" in response.read()
        connection.close()
        state.ready = False
        status, _content_type, body = render_path("/readyz", state, lambda: "")
        assert status == 503
        assert "not_ready" in body
    finally:
        server.stop()


async def test_run_missing_spec_is_fatal(tmp_path) -> None:
    settings = RuntimeSettings(
        task_spec_path=str(tmp_path / "missing.json"), health_port=0
    )
    assert await run(settings) == EXIT_FATAL


def _docx_bytes(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", f"<w:p><w:t>{text}</w:t></w:p>")
    return buffer.getvalue()


def _xlsx_bytes(text: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/sharedStrings.xml", f"<t>{text}</t>")
    return buffer.getvalue()


def test_extract_text_formats() -> None:
    assert extract_text("md", b"# hello") == "# hello"
    assert "docx text" in extract_text("docx", _docx_bytes("docx text"))
    assert "sheet text" in extract_text("xlsx", _xlsx_bytes("sheet text"))
    assert "Hello PDF" in extract_text("pdf", b"BT (Hello PDF) Tj ET")
    assert extract_text("txt", b"\xff\xfe")  # latin-1 fallback


def test_extract_rejects_executable_and_bad_zip() -> None:
    with pytest.raises(FatalError):
        extract_text("md", b"MZ\x90\x00")
    with pytest.raises(FatalError):
        extract_text("docx", b"not a zip")
    assert extract_text("docx", _docx_bytes("x"))


def test_render_docx_roundtrip() -> None:
    payload = render_docx("# Title\n\nbody")
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        xml = archive.read("word/document.xml").decode()
    assert "Title" in xml
    assert "body" in xml


def test_ops_simhash_and_near_duplicate() -> None:
    first = ops.simhash("the quick brown fox jumps over the lazy dog")
    second = ops.simhash("the quick brown fox jumps over the lazy dog")
    other = ops.simhash("completely different content")
    assert first == second
    assert ops.hamming(first, second) == 0
    assert ops.is_near_duplicate(first, [second], 0.9)
    assert not ops.is_near_duplicate(other, [first], 0.99)


def test_ops_quality_and_aggregate() -> None:
    rows = [{"a": 1, "b": ""}, {"a": 3, "b": "x"}]
    quality = ops.update_quality({}, rows)
    assert quality["rows"] == 2
    assert quality["empty_by_field"] == {"b": 1}
    aggregate = ops.update_aggregate({}, rows)
    assert aggregate["a"]["mean"] == 2
    assert aggregate["a"]["max"] == 3


def test_ops_parse_and_serialize() -> None:
    text = '{"a": 1}\n\n{"a": 2}\n'
    assert parse_jsonl(text) == [{"a": 1}, {"a": 2}]
    csv_rows = ops.parse_rows("a,b\n1,2\n", csv_mode=True)
    assert csv_rows == [{"a": "1", "b": "2"}]
    payload = ops.to_jsonl([{"b": 2, "a": 1}])
    assert json.loads(payload) == {"b": 2, "a": 1}
    csv_bytes = ops.to_csv([{"a": 1, "b": 2}])
    assert csv_bytes.startswith(b"a,b")


def test_review_rules_variants() -> None:
    sast = rules.sast_findings(["critical sql injection", "low info leak"], ["s"])
    assert {item["severity"] for item in sast} == {"critical", "minor"}
    incident = rules.incident_findings(
        ["error db timeout", "error db timeout", "ok"], ["s"], 5
    )
    assert len(incident) == 1
    contract = rules.contract_findings(["breaking: removed required field"], ["s"])
    assert contract[0]["severity"] == "critical"
    ordered = rules.sort_findings(
        [{"severity": "minor", "rule": "b"}, {"severity": "blocker", "rule": "a"}]
    )
    assert [item["rule"] for item in ordered] == ["a", "b"]


def test_task_view_and_store_defaults() -> None:
    spec = make_spec(TaskType.CODE_DEV, {"targets": ["a.py"], "repo": {"url": "s3://x"}})
    store = make_store(spec)
    assert store.root_uri.endswith(f"{spec.id}/")
    assert metrics.render()  # module-level registry remains renderable