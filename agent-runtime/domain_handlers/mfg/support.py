"""Execution helpers shared by the 55 大型科技制造企业 domain handlers.

Every handler is a real ``StepHandler`` plugin: it validates inputs, runs a
deterministic domain algorithm, optionally enriches the result through the
model gateway with JSON-schema validation, and emits artifacts through the
runtime artifact sink.  No handler writes back to a business system.
"""

from __future__ import annotations

import csv
import hashlib
import inspect
import io
import json
import logging
import math
import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any, ClassVar

from jsonschema import Draft202012Validator

from domain_handlers.mfg.contracts import ArtifactRef, StepResult, StepType

LOGGER = logging.getLogger("tidal_runtime.domain_handlers.mfg")

NARRATIVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "recommendations": {"type": "array", "items": {"type": "string"}},
        "risks": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary"],
    "additionalProperties": True,
}

VIN_RE = re.compile(r"\b[A-HJ-NPR-Z0-9]{17}\b")
VIN_PREFIX_RE = re.compile(r"(?i)\bvin[0-9a-z]{17}\b")
HEX_RE = re.compile(r"\b[0-9a-f]{8,}\b", re.IGNORECASE)
NUMBER_RE = re.compile(r"\d+")
SPACE_RE = re.compile(r"\s+")


class DomainInputError(ValueError):
    """Raised when a domain handler receives unusable inputs."""


# --------------------------------------------------------------------------
# context / input resolution
# --------------------------------------------------------------------------
def resolve_value(value: Any, ctx: Any) -> Any:
    """Resolve ``${param}`` and ``step_id.output`` references recursively."""

    if isinstance(value, str):
        if value.startswith("${") and value.endswith("}"):
            key = value[2:-1]
            params = getattr(ctx, "params", None) or {}
            if isinstance(params, Mapping) and key in params:
                return params[key]
            found = _lookup_step_output(ctx, key)
            if found is not _MISSING:
                return found
            return value
        head, sep, rest = value.partition(".")
        if sep:
            resolved = (
                getattr(ctx, "resolved_context", None)
                or getattr(ctx, "step_outputs", None)
                or {}
            )
            if (
                head in resolved
                and isinstance(resolved[head], Mapping)
                and rest in resolved[head]
            ):
                return resolved[head][rest]
        return value
    if isinstance(value, list):
        return [resolve_value(item, ctx) for item in value]
    if isinstance(value, tuple):
        return tuple(resolve_value(item, ctx) for item in value)
    if isinstance(value, dict):
        return {key: resolve_value(item, ctx) for key, item in value.items()}
    return value


_MISSING = object()


def _lookup_step_output(ctx: Any, key: str) -> Any:
    outputs = getattr(ctx, "step_outputs", None)
    if not isinstance(outputs, Mapping):
        return _MISSING
    if key in outputs:
        return outputs[key]
    for step_id in sorted(outputs, key=str):
        value = outputs[step_id]
        if isinstance(value, Mapping) and key in value:
            return value[key]
    return _MISSING


def resolve_inputs(step: Any, ctx: Any) -> dict[str, Any]:
    raw = getattr(step, "inputs", {}) or {}
    if isinstance(raw, list):
        raw = {"artifacts": raw}
    return {key: resolve_value(value, ctx) for key, value in dict(raw).items()}


def ctx_param(ctx: Any, key: str, default: Any = None) -> Any:
    params = getattr(ctx, "params", None) or {}
    if isinstance(params, Mapping):
        return params.get(key, default)
    return default


def fan_out_values(inputs: Mapping[str, Any], ctx: Any, *candidate_keys: str) -> list[Any]:
    """Return the collection a step is fanned out over.

    The shared engine may invoke a fanned-out handler once with a scalar value.
    This helper accepts an explicit input collection, a workflow param, or the
    singular value so the handler is executable in both modes.
    """

    for key in candidate_keys:
        value = inputs.get(key)
        if isinstance(value, list):
            return list(value)
    for key in candidate_keys:
        value = ctx_param(ctx, key)
        if isinstance(value, list):
            return list(value)
    for key in candidate_keys:
        value = inputs.get(key)
        if value not in (None, "", [], {}):
            return [value]
    return []


# --------------------------------------------------------------------------
# tolerant record/table coercion
# --------------------------------------------------------------------------
def as_records(value: Any) -> list[dict[str, Any]]:
    """Coerce any domain payload into a list of records without failing."""

    if value is None:
        return []
    if isinstance(value, Mapping):
        for key in ("records", "items", "rows", "findings", "data"):
            inner = value.get(key)
            if isinstance(inner, list):
                return as_records(inner)
        return [dict(value)]
    if isinstance(value, (list, tuple, set)):
        out: list[dict[str, Any]] = []
        for item in value:
            out.extend(as_records(item))
        return out
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("[", "{")):
            try:
                return as_records(json.loads(stripped))
            except json.JSONDecodeError:
                return [{"value": value}]
        return [{"value": value}]
    return [{"value": value}]


def as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, Mapping) else {}
    return {}


def as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, list):
        return list(value)
    if isinstance(value, (tuple, set)):
        return list(value)
    if isinstance(value, Mapping):
        return list(value.values())
    return [value]


def as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=str)


def pick(record: Mapping[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in record and record[key] not in (None, ""):
            return record[key]
    return default


def as_float(value: Any, default: float = 0.0) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", ""))
        except ValueError:
            return default
    return default


def as_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return default
    return default


def numeric_series(value: Any) -> list[float]:
    if isinstance(value, Mapping):
        for key in ("values", "series", "points"):
            if isinstance(value.get(key), list):
                return [as_float(item) for item in value[key]]
        return []
    return [as_float(item) for item in as_list(value) if isinstance(item, (int, float, str))]


# --------------------------------------------------------------------------
# statistics
# --------------------------------------------------------------------------
def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def stdev(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    avg = mean(values)
    return math.sqrt(sum((v - avg) ** 2 for v in values) / (len(values) - 1))


def percentile(values: Sequence[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * max(0.0, min(100.0, pct)) / 100.0
    lower = math.floor(rank)
    upper = math.ceil(rank)
    if lower == upper:
        return ordered[lower]
    fraction = rank - lower
    return ordered[lower] * (1 - fraction) + ordered[upper] * fraction


def cpk(values: Sequence[float], lsl: float, usl: float) -> float | None:
    if len(values) < 2 or usl <= lsl:
        return None
    sigma = stdev(values)
    if sigma == 0:
        return None
    avg = mean(values)
    return round(min((usl - avg), (avg - lsl)) / (3 * sigma), 3)


def relative_drift(values: Sequence[float]) -> float:
    if len(values) < 4:
        return 0.0
    half = len(values) // 2
    first = mean(values[:half])
    second = mean(values[half:])
    if first == 0:
        return 0.0
    return round((second - first) / abs(first), 4)


def linear_forecast(values: Sequence[float], periods: int) -> float:
    if not values:
        return 0.0
    if len(values) < 2:
        return values[0] * periods
    x_mean = (len(values) - 1) / 2
    y_mean = mean(values)
    numerator = sum((i - x_mean) * (v - y_mean) for i, v in enumerate(values))
    denominator = sum((i - x_mean) ** 2 for i in range(len(values)))
    slope = numerator / denominator if denominator else 0.0
    intercept = y_mean - slope * x_mean
    return sum(max(0.0, intercept + slope * (len(values) - 1 + step)) for step in range(1, periods + 1))


def risk_band(score: float, high: float, medium: float) -> str:
    if score >= high:
        return "high"
    if score >= medium:
        return "medium"
    return "low"


# --------------------------------------------------------------------------
# text / clustering
# --------------------------------------------------------------------------
def normalize_log(text: Any) -> str:
    lowered = as_text(text).lower()
    lowered = VIN_PREFIX_RE.sub("<vin>", lowered)
    lowered = VIN_RE.sub("<vin>", lowered)
    lowered = HEX_RE.sub("<hex>", lowered)
    lowered = NUMBER_RE.sub("<n>", lowered)
    return SPACE_RE.sub(" ", lowered).strip()


def redact_text(text: Any) -> str:
    stripped = VIN_PREFIX_RE.sub("<vin>", as_text(text))
    return VIN_RE.sub("<vin>", stripped)


def token_set(text: Any) -> set[str]:
    return {tok for tok in re.findall(r"[a-z0-9_]+", as_text(text).lower()) if len(tok) > 1}


def jaccard(left: Any, right: Any) -> float:
    a, b = token_set(left), token_set(right)
    if not a and not b:
        return 0.0
    return round(len(a & b) / len(a | b), 4)


def cluster_records(
    records: Sequence[Mapping[str, Any]],
    feature_keys: Sequence[str],
    *,
    min_size: int = 1,
) -> list[dict[str, Any]]:
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for record in records:
        signature = tuple(normalize_log(pick(record, key, default="")) for key in feature_keys)
        groups.setdefault(signature, []).append(dict(record))
    clusters = []
    for signature, members in groups.items():
        if len(members) < min_size:
            continue
        cluster_id = hashlib.sha256("|".join(signature).encode()).hexdigest()[:12]
        clusters.append(
            {
                "cluster_id": cluster_id,
                "signature": list(signature),
                "size": len(members),
                "first_seen": min((as_text(pick(m, "ts", "timestamp", default="")) for m in members), default=""),
                "sample": members[0],
            }
        )
    clusters.sort(key=lambda c: (-c["size"], c["cluster_id"]))
    return clusters


# --------------------------------------------------------------------------
# serialization
# --------------------------------------------------------------------------
def encode_payload(payload: Any) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    return json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")


def to_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=2, default=str)


def _flat(value: Any) -> Any:
    if isinstance(value, (list, tuple, dict)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return value


def to_csv(rows: Sequence[Mapping[str, Any]], columns: Sequence[str] | None = None) -> str:
    records = [dict(row) for row in rows]
    if not records:
        records = [{"status": "no_data"}]
    if columns is None:
        columns = []
        for record in records:
            for key in record:
                if key not in columns:
                    columns.append(key)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=list(columns), extrasaction="ignore")
    writer.writeheader()
    for record in records:
        writer.writerow({column: _flat(record.get(column, "")) for column in columns})
    return buffer.getvalue()


def md_table(rows: Sequence[Mapping[str, Any]], columns: Sequence[str] | None = None) -> str:
    records = [dict(row) for row in rows]
    if not records:
        return "_(no rows)_\n"
    if columns is None:
        columns = []
        for record in records:
            for key in record:
                if key not in columns:
                    columns.append(key)
    header = "| " + " | ".join(str(c) for c in columns) + " |"
    divider = "|" + "|".join("---" for _ in columns) + "|"
    lines = [header, divider]
    for record in records:
        cells = [str(_flat(record.get(column, ""))).replace("|", "\\|") for column in columns]
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def to_markdown(title: str, sections: Mapping[str, Any]) -> str:
    lines = [f"# {title}", ""]
    for heading, body in sections.items():
        lines.append(f"## {heading}")
        lines.append("")
        if isinstance(body, str):
            lines.append(body)
        elif isinstance(body, list) and body and isinstance(body[0], Mapping):
            lines.append(md_table(body))
        else:
            lines.append("```json")
            lines.append(to_json(body))
            lines.append("```")
        lines.append("")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# artifacts and LLM
# --------------------------------------------------------------------------
async def maybe_tool(
    ctx: Any,
    server: str,
    tool: str,
    arguments: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Call an allow-listed MCP tool; degrade to deterministic logic on failure."""

    client = getattr(ctx, "mcp", None)
    call = getattr(client, "call", None) if client is not None else None
    if not callable(call):
        return []
    try:
        result = call(server, tool, dict(arguments or {}))
        if inspect.isawaitable(result):
            result = await result
    except Exception as exc:  # noqa: BLE001 - tool access is best-effort enrichment
        LOGGER.warning("mcp tool %s/%s unavailable: %s", server, tool, exc)
        return []
    if isinstance(result, Mapping):
        for key in ("rows", "items", "records", "data", "result", "content"):
            if isinstance(result.get(key), list):
                return as_records(result[key])
    return as_records(result)


async def emit(ctx: Any, name: str, payload: Any) -> ArtifactRef:
    data = encode_payload(payload)
    uri = f"memory://artifacts/{name}"
    sink = getattr(ctx, "artifacts", None)
    if sink is not None and callable(getattr(sink, "put", None)):
        result = sink.put(name, data)
        if inspect.isawaitable(result):
            result = await result
        if isinstance(result, str):
            uri = result
        elif isinstance(result, Mapping) and result.get("uri"):
            uri = str(result["uri"])
    return ArtifactRef(
        name=name,
        uri=uri,
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _usage_tokens(usage: Any) -> int:
    if isinstance(usage, Mapping):
        if isinstance(usage.get("total_tokens"), int):
            return int(usage["total_tokens"])
        return as_int(usage.get("prompt_tokens")) + as_int(usage.get("completion_tokens"))
    total = getattr(usage, "total_tokens", None)
    if isinstance(total, int):
        return total
    return as_int(getattr(usage, "prompt_tokens", 0)) + as_int(
        getattr(usage, "completion_tokens", 0)
    )


def _parse_llm_result(result: Any) -> tuple[Any, int]:
    payload = result
    tokens = 0
    if isinstance(result, Mapping):
        tokens = _usage_tokens(result.get("usage"))
        if "choices" in result:
            choices = result.get("choices") or []
            if choices:
                message = choices[0].get("message", {}) if isinstance(choices[0], Mapping) else {}
                payload = message.get("content")
        elif "text" in result:
            payload = result["text"]
        elif "content" in result:
            payload = result["content"]
    elif hasattr(result, "content"):
        tokens = _usage_tokens(getattr(result, "usage", None))
        payload = result.content
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except json.JSONDecodeError:
            payload = None
    return payload, tokens


async def _invoke(
    client: Any,
    system: str,
    user: str,
    schema: dict[str, Any],
    model: str,
) -> Any:
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    for method, kwargs in (
        ("complete_json", {"system": system, "user": user, "schema": schema, "model": model}),
        (
            "chat",
            {
                "messages": messages,
                "model": model,
                "temperature": 0.0,
                "response_format": {"type": "json_object"},
            },
        ),
        ("complete", {"prompt": user, "system": system, "model": model}),
    ):
        fn = getattr(client, method, None)
        if not callable(fn):
            continue
        try:
            result = fn(**kwargs)
        except TypeError:
            try:
                result = fn(messages, model) if method == "chat" else fn(user)
            except TypeError:
                continue
        if inspect.isawaitable(result):
            result = await result
        return result
    if callable(client):
        result = client(user)
        if inspect.isawaitable(result):
            result = await result
        return result
    return None


async def narrative(
    ctx: Any,
    *,
    system: str,
    user: str,
    fallback: dict[str, Any],
    schema: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], int]:
    """Ask the model gateway for a structured narrative; never fail the step."""

    client = getattr(ctx, "llm", None)
    if client is None:
        return fallback, 0
    active_schema = schema or NARRATIVE_SCHEMA
    model = (
        as_text(ctx_param(ctx, "model_alias", None))
        or as_text(getattr(getattr(ctx, "task", None), "model_alias", None))
        or "deepseek-v4.1-flash-1017"
    )
    try:
        raw = await _invoke(client, system, user, active_schema, model)
    except Exception as exc:  # noqa: BLE001 - enrichment must not fail the step
        LOGGER.warning("llm narrative unavailable: %s", exc)
        return fallback, 0
    payload, tokens = _parse_llm_result(raw)
    if not isinstance(payload, Mapping):
        return fallback, tokens
    try:
        Draft202012Validator(active_schema).validate(dict(payload))
    except Exception:  # noqa: BLE001 - schema mismatch falls back deterministically
        LOGGER.warning("llm narrative rejected by schema validation")
        return fallback, tokens
    return dict(payload), tokens


# --------------------------------------------------------------------------
# handler base
# --------------------------------------------------------------------------
def validate_required(inputs: Mapping[str, Any], required: Sequence[str], handler: str) -> None:
    missing = [key for key in required if key not in inputs or inputs[key] is None]
    if missing:
        raise DomainInputError(f"{handler}: missing required input(s): {', '.join(missing)}")


class DomainHandler:
    """Base class implementing the shared-engine ``StepHandler`` protocol."""

    name: ClassVar[str] = ""
    us: ClassVar[tuple[str, ...]] = ()
    required: ClassVar[tuple[str, ...]] = ()
    description: ClassVar[str] = ""

    async def execute(self, step: Any, ctx: Any) -> StepResult:
        if step.type is not StepType.DOMAIN:
            raise DomainInputError(f"{self.name}: expected a domain step")
        if callable(getattr(ctx, "should_drain", None)) and ctx.should_drain():
            return StepResult.preempted(reason="drain")
        inputs = resolve_inputs(step, ctx)
        validate_required(inputs, self.required, self.name)
        payloads, tokens = await self.run(inputs, ctx, step)
        refs: list[ArtifactRef] = []
        for index, (default_name, payload) in enumerate(payloads):
            name = step.outputs[index] if index < len(step.outputs) else default_name
            refs.append(await emit(ctx, name, payload))
        outputs = {ref.name: ref.uri for ref in refs}
        for declared in step.outputs:
            outputs.setdefault(declared, refs[-1].uri if refs else "")
        return StepResult.ok(
            outputs=outputs,
            artifacts={ref.name: ref.uri for ref in refs},
            tokens_used=tokens,
            detail={
                "handler": self.name,
                "us": list(self.us),
                "artifacts": [ref.name for ref in refs],
            },
        )

    async def run(
        self,
        inputs: Mapping[str, Any],
        ctx: Any,
        step: Any,
    ) -> tuple[list[tuple[str, Any]], int]:
        raise NotImplementedError


def count_by(records: Sequence[Mapping[str, Any]], key: str) -> list[tuple[str, int]]:
    counter = Counter(as_text(record.get(key, "")) for record in records)
    return sorted(counter.items(), key=lambda item: (-item[1], item[0]))