"""T11-07: data handler, SQL guard, resume consistency and PII-before-write."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError as PydanticValidationError
from tidal_runtime.errors import DrainRequested, FatalError
from tidal_runtime.handlers.data.handler import DataHandler
from tidal_runtime.handlers.data.params import DataParams
from tidal_runtime.handlers.data.sql_guard import assert_read_only

from tests.unit.runtime.conftest import make_spec, make_store
from tidal.models import TaskType


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t VALUES (1)",
        "UPDATE t SET x = 1",
        "DELETE FROM t",
        "DROP TABLE t",
        "ALTER TABLE t ADD c int",
        "TRUNCATE t",
        "CREATE TABLE t (id int)",
        "SELECT * FROM t; DELETE FROM t",
        "WITH x AS (SELECT 1) DELETE FROM t",
    ],
)
def test_sql_rejects_dml_ddl(sql: str) -> None:
    with pytest.raises(FatalError):
        assert_read_only(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT id FROM t WHERE day = '2026-11-22' LIMIT 10",
        "with x as (select id from t) select * from x",
        "SELECT 'DELETE FROM t' AS note",
        "-- comment\nSELECT id FROM t;",
    ],
)
def test_sql_allows_select_with_limit(sql: str) -> None:
    assert_read_only(sql)


def test_params_reject_write_sql_at_boundary() -> None:
    with pytest.raises(PydanticValidationError):
        DataParams(operations=["sql_review"], input_uri="s3://x/y", sql="DELETE FROM t")


def _data_spec(store, rows, *, operations=("dedup", "pii_mask"), row_limit=5_000_000,
               shard_rows=1000, sql=None, output_format="jsonl"):
    store.objects["inputs/rows.jsonl"] = b"".join(
        (json.dumps(row) + "\n").encode() for row in rows
    )
    params = {
        "operations": list(operations),
        "input_uri": store.root_uri + "inputs/rows.jsonl",
        "output_format": output_format,
        "row_limit": row_limit,
        "shard_rows": shard_rows,
        "dedup": {"exact": True, "near": False},
    }
    if sql is not None:
        params["sql"] = sql
    return make_spec(TaskType.DATA, params)


def _rows_with_duplicates(count: int = 1000):
    unique = [
        {"id": i, "email": f"user{i}@example.com", "v": i} for i in range(count)
    ]
    return unique + [dict(row) for row in unique]


async def test_pii_masked_before_write(ctx_factory) -> None:
    store = make_store()
    spec = _data_spec(store, [{"id": 1, "email": "a@example.com", "phone": "13800138000"}])
    ctx = ctx_factory(spec, store=store)
    result = await DataHandler().run(ctx, DataHandler().validate_params(spec.params))
    payload = store.objects["artifacts/output.jsonl"]
    assert b"a@example.com" not in payload
    assert b"13800138000" not in payload
    assert b"[REDACTED]" in payload
    assert result.summary["masked_values"] >= 1


async def test_row_limit_truncates(ctx_factory) -> None:
    store = make_store()
    rows = [{"id": i, "email": f"u{i}@example.com"} for i in range(4)]
    spec = _data_spec(store, rows, operations=(), row_limit=2, shard_rows=1000)
    ctx = ctx_factory(spec, store=store)
    result = await DataHandler().run(ctx, DataHandler().validate_params(spec.params))
    assert result.summary["truncated"] is True
    assert len(store.objects["artifacts/output.jsonl"].decode().splitlines()) == 2


async def test_dedup_shard_resume_consistent(ctx_factory) -> None:
    rows = _rows_with_duplicates(1000)
    spec = _data_spec(make_store(), rows, operations=("dedup",), shard_rows=1000)

    # First run is interrupted after the first shard checkpoint.
    store = make_store(spec)
    store.objects["inputs/rows.jsonl"] = b"".join(
        (json.dumps(row) + "\n").encode() for row in rows
    )
    ctx = ctx_factory(spec, store=store)
    original = ctx.checkpoint

    async def interrupting(step, blob):
        uri = await original(step, blob)
        if step == 2:
            raise DrainRequested(step)
        return uri

    ctx.checkpoint = interrupting
    with pytest.raises(DrainRequested):
        await DataHandler().run(ctx, DataHandler().validate_params(spec.params))

    # Resume in a new context sharing object storage.
    resumed = ctx_factory(spec, store=store)
    resumed_result = await DataHandler().run(
        resumed, DataHandler().validate_params(spec.params)
    )
    resumed_output = store.objects["artifacts/output.jsonl"]

    # Fresh full run for comparison.
    fresh_store = make_store(spec)
    fresh_store.objects["inputs/rows.jsonl"] = store.objects["inputs/rows.jsonl"]
    fresh_ctx = ctx_factory(spec, store=fresh_store)
    fresh_result = await DataHandler().run(
        fresh_ctx, DataHandler().validate_params(spec.params)
    )
    fresh_output = fresh_store.objects["artifacts/output.jsonl"]

    assert resumed_output == fresh_output
    assert resumed_result.summary["rows_out"] == fresh_result.summary["rows_out"] == 1000
    assert resumed_result.summary["deduped_exact"] == fresh_result.summary["deduped_exact"] == 1000


async def test_sql_review_artifact(ctx_factory) -> None:
    store = make_store()
    spec = _data_spec(
        store,
        [{"id": 1, "v": 2}],
        operations=("sql_review",),
        sql="SELECT * FROM orders",
    )
    ctx = ctx_factory(spec, store=store)
    await DataHandler().run(ctx, DataHandler().validate_params(spec.params))
    report = store.objects["artifacts/sql-review.md"].decode()
    assert "SQL review" in report
    assert "SELECT *" in report


async def test_csv_output(ctx_factory) -> None:
    store = make_store()
    rows = [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]
    spec = _data_spec(store, rows, operations=(), output_format="csv")
    ctx = ctx_factory(spec, store=store)
    await DataHandler().run(ctx, DataHandler().validate_params(spec.params))
    csv_bytes = store.objects["artifacts/output.csv"].decode()
    assert csv_bytes.splitlines()[0] == "id,name"
    assert len(csv_bytes.strip().splitlines()) == 3


async def test_classify_transform_labels_and_manual_review(ctx_factory) -> None:
    store = make_store()
    rows = [
        {"ticket": "申请退款，发票金额 128 元"},
        {"ticket": "登录失败，提示密码错误"},
        {"ticket": "完全无关的闲聊内容"},
    ]
    spec = _data_spec(
        store,
        rows,
        operations=("classify",),
        output_format="xlsx",
    )
    params = dict(spec.params)
    # shard_rows >= 1 and the default operation set is used.
    contextual = make_spec(TaskType.DATA, params)
    ctx = ctx_factory(contextual, store=store)
    result = await DataHandler().run(
        ctx, DataHandler().validate_params(contextual.params)
    )
    assert result.summary["classified"] == 3
    assert "artifacts/output.xlsx" in store.objects
    assert "artifacts/classify-report.json" in store.objects
    # The deterministic taxonomy is visible in the materialised JSONL parts.
    part = store.objects["parts/shard-0000.jsonl"].decode()
    assert '"category": "账务"' in part
    assert '"category": "账号"' in part
    assert '"needs_manual_review": true' in part


async def test_extract_transform_finds_deterministic_entities(ctx_factory) -> None:
    store = make_store()
    rows = [
        {
            "text": "联系 alice@example.com 或 13800138000，订单 AB-123456，"
            "金额 256.00 元，日期 2026-11-20"
        }
    ]
    spec = _data_spec(store, rows, operations=("extract",))
    ctx = ctx_factory(spec, store=store)
    result = await DataHandler().run(ctx, DataHandler().validate_params(spec.params))
    part = store.objects["parts/shard-0000.jsonl"].decode()
    payload = json.loads(part.splitlines()[0])
    assert payload["extracted"]["email"] == ["alice@example.com"]
    assert payload["extracted"]["phone"] == ["13800138000"]
    assert payload["extracted"]["amount"] == ["256.00 元"]
    assert payload["extracted"]["date"] == ["2026-11-20"]
    assert payload["extracted"]["id"] == ["AB-123456"]
    assert result.summary["extracted"] >= 5
    assert "artifacts/extract-report.json" in store.objects