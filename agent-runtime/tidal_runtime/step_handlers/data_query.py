"""data_query: read-only, bounded, masked data-platform query."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from typing import Any, Protocol

from tidal.workflow import StepDef, StepResult

from tidal_runtime.errors import FatalError
from tidal_runtime.handlers.data.sql_guard import assert_read_only
from tidal_runtime.step_handlers.base import (
    context_value,
    failure,
    masked_row,
    resolved_inputs,
)

TRAILING_LIMIT = re.compile(
    r"(?is).*\bLIMIT\s+\d+\s*(?:OFFSET\s+\d+\s*)?$"
)


class DataQueryAdapter(Protocol):
    async def query(
        self, sql: str, *, timeout_s: float, max_rows: int
    ) -> list[Mapping[str, Any]]: ...


class DataQueryHandler:
    name = "data_query"

    def __init__(
        self,
        adapter: DataQueryAdapter | None = None,
        *,
        timeout_s: float = 30.0,
        max_rows: int = 1000,
    ) -> None:
        self._adapter = adapter
        self._timeout_s = timeout_s
        self._max_rows = max_rows

    async def execute(self, step: StepDef, ctx: Any) -> StepResult:
        try:
            inputs = resolved_inputs(step, ctx)
            sql = inputs.get("sql") or inputs.get("query")
            if not isinstance(sql, str) or not sql.strip():
                raise FatalError("data_query requires sql")
            assert_read_only(sql)
            max_rows = int(inputs.get("max_rows") or self._max_rows)
            limit = int(inputs.get("limit") or max_rows)
            if max_rows < 1 or limit < 1:
                raise FatalError("row limits must be positive")
            sql_with_limit = _with_limit(sql, limit)
            adapter = self._adapter
            if adapter is None:
                raise FatalError("data_query adapter is not configured")
            rows = await adapter.query(
                sql_with_limit,
                timeout_s=float(inputs.get("timeout_s") or self._timeout_s),
                max_rows=max_rows,
            )
            truncated = len(rows) > max_rows
            selected = list(rows[:max_rows])
            mask_columns = self._mask_columns(inputs, ctx)
            masked = [
                masked_row(row, mask_columns) if isinstance(row, Mapping) else row
                for row in selected
            ]
            outputs, artifacts = await self._project_outputs(
                step, ctx, masked, sql_with_limit, truncated
            )
            return StepResult.ok(
                outputs,
                artifacts=artifacts,
                detail={
                    "read_only": True,
                    "masked_columns": list(mask_columns),
                    "rows": len(masked),
                },
            )
        except FatalError as exc:
            return failure(exc)
        except Exception as exc:  # noqa: BLE001 - platform outages retry
            return failure(exc) if getattr(exc, "code", "") in {"retryable", "upstream_error"} else StepResult.retryable(
                str(exc) or "data_query failed"
            )

    @staticmethod
    def _mask_columns(inputs: Mapping[str, Any], ctx: Any) -> list[str]:
        columns = inputs.get("mask_columns") or []
        obligations = getattr(ctx, "obligations", None)
        if not isinstance(obligations, Mapping):
            obligations = context_value(ctx, "obligations", {}) or {}
        if isinstance(obligations, Mapping):
            policy_columns = obligations.get("mask_columns") or []
        else:
            policy_columns = []
        if not isinstance(columns, (list, tuple)):
            raise FatalError("mask_columns must be a list")
        if not isinstance(policy_columns, (list, tuple)):
            raise FatalError("policy mask_columns must be a list")
        merged = list(dict.fromkeys([*columns, *policy_columns]))
        return [str(column) for column in merged]

    @staticmethod
    async def _project_outputs(
        step: StepDef,
        ctx: Any,
        rows: list[Any],
        sql: str,
        truncated: bool,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        outputs: dict[str, Any] = {
            "rows": rows,
            "row_count": len(rows),
            "truncated": truncated,
            "sql": sql,
        }
        sink = getattr(ctx, "artifacts", None)
        artifacts: dict[str, str] = {}
        for name in step.outputs:
            key = str(name)
            outputs[key] = rows
            if sink is not None and hasattr(sink, "put"):
                payload = json.dumps(rows, ensure_ascii=False, default=str).encode()
                artifacts[key] = await sink.put(key, payload)
        return outputs, artifacts


def _with_limit(sql: str, limit: int) -> str:
    """Bound a SELECT without trusting substring matches for ``limit``.

    A trailing top-level ``LIMIT n [OFFSET m]`` is preserved; every other
    statement is wrapped in a derived table so column names or nested limits
    cannot suppress the outer bound.
    """

    statement = sql.strip().rstrip(";")
    if TRAILING_LIMIT.match(statement):
        return statement
    return f"SELECT * FROM ({statement}) AS tidal_bounded LIMIT {int(limit)}"