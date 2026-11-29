"""T11-06: review (read-only, PII, no fabrication) and doc handlers."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.doc.handler import DocHandler
from tidal_runtime.handlers.review.handler import ReviewHandler

from tests.unit.runtime.conftest import FakeLLM, make_spec, make_store
from tidal.models import TaskType


def _review_spec(store, uri_name, text, *, target="incident", kind="logs", mcp=()):
    store.objects[uri_name] = text.encode()
    return make_spec(
        TaskType.REVIEW,
        {
            "target": target,
            "inputs": [{"kind": kind, "uri": store.root_uri + uri_name}],
        },
        allowed_mcp_tools=mcp,
    )


async def test_review_readonly_no_shell(ctx_factory) -> None:
    source = Path(__file__).resolve().parents[4] / "agent-runtime" / "tidal_runtime"
    for path in (source / "handlers/review").glob("*.py"):
        text = path.read_text()
        assert "subprocess" not in text
        assert "os.system" not in text
        assert "eval(" not in text


async def test_review_pii_redacted(ctx_factory) -> None:
    store = make_store()
    spec = _review_spec(
        store,
        "logs/app.log",
        "error user alice@example.com phone 13800138000 failed",
    )
    ctx = ctx_factory(spec, store=store)
    result = await ReviewHandler().run(
        ctx, ReviewHandler().validate_params(spec.params)
    )
    evidence = store.objects["artifacts/evidence.jsonl"].decode()
    assert "alice@example.com" not in evidence
    assert "13800138000" not in evidence
    assert "[REDACTED]" in evidence
    assert result.summary["findings"] >= 1


async def test_review_inconclusive_not_fabricated(ctx_factory) -> None:
    store = make_store()
    spec = _review_spec(store, "docs/empty.md", "   \n\n", target="docs", kind="docs")
    ctx = ctx_factory(spec, store=store)
    result = await ReviewHandler().run(
        ctx, ReviewHandler().validate_params(spec.params)
    )
    report = store.objects["artifacts/triage.md"].decode()
    assert "无法判定" in report
    assert result.summary["findings"] == 0


async def test_review_sql_findings(ctx_factory) -> None:
    store = make_store()
    spec = _review_spec(
        store,
        "sql/query.sql",
        "SELECT * FROM orders;\nUPDATE orders SET x = 1;",
        target="sql",
        kind="sql",
    )
    ctx = ctx_factory(spec, store=store)
    result = await ReviewHandler().run(
        ctx, ReviewHandler().validate_params(spec.params)
    )
    findings = json.loads(store.objects["artifacts/findings.json"])
    rules = {finding["rule"] for finding in findings}
    assert "sql.select_star" in rules
    assert "sql.write_update" in rules
    assert result.summary["findings"] >= 2


async def test_review_mcp_allowlist(ctx_factory) -> None:
    store = make_store()
    spec = make_spec(
        TaskType.REVIEW,
        {
            "target": "incident",
            "inputs": [{"kind": "logs", "mcp_tool": "read_logs"}],
        },
        allowed_mcp_tools=(),
    )
    ctx = ctx_factory(spec, store=store)
    with pytest.raises(FatalError):
        await ReviewHandler().run(ctx, ReviewHandler().validate_params(spec.params))


def _doc_spec(store, *, formats=("md",), media="md", text="# Spec\n\nHello world\n"):
    store.objects["inputs/spec.md"] = text.encode()
    return make_spec(
        TaskType.DOC,
        {
            "template": "prd",
            "sources": [
                {
                    "name": "spec",
                    "uri": store.root_uri + "inputs/spec.md",
                    "media_type": media,
                }
            ],
            "output_formats": list(formats),
        },
    )


async def test_doc_section_checkpoint_and_citations(ctx_factory) -> None:
    store = make_store()
    spec = _doc_spec(store)
    ctx = ctx_factory(spec, store=store, llm=FakeLLM(response="not json"))
    result = await DocHandler().run(ctx, DocHandler().validate_params(spec.params))
    assert result.status.value == "succeeded"
    citations = json.loads(store.objects["artifacts/citations.json"])
    outline = json.loads(store.objects["artifacts/outline.json"])
    assert set(citations) == set(outline)
    for section, entries in citations.items():
        assert entries, f"section {section} has no citation"
    checkpoint = json.loads(store.objects["checkpoints/latest.json"])
    assert checkpoint["step"] >= 3 + len(outline) - 1
    assert "output.md" in store.objects["artifacts/manifest.json"].decode()


async def test_doc_rejects_macro_file(ctx_factory) -> None:
    store = make_store()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("xl/workbook.xml", "<workbook/>")
        archive.writestr("xl/vbaProject.bin", b"macro")
    store.objects["inputs/macro.xlsx"] = buffer.getvalue()
    spec = make_spec(
        TaskType.DOC,
        {
            "template": "table_docs",
            "sources": [
                {
                    "name": "macro",
                    "uri": store.root_uri + "inputs/macro.xlsx",
                    "media_type": "xlsx",
                }
            ],
        },
    )
    ctx = ctx_factory(spec, store=store)
    with pytest.raises(FatalError, match="macro"):
        await DocHandler().run(ctx, DocHandler().validate_params(spec.params))


async def test_doc_renders_docx(ctx_factory) -> None:
    store = make_store()
    spec = _doc_spec(store, formats=("md", "docx"))
    ctx = ctx_factory(spec, store=store)
    await DocHandler().run(ctx, DocHandler().validate_params(spec.params))
    payload = store.objects["artifacts/output.docx"]
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        assert "word/document.xml" in archive.namelist()