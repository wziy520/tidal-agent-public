"""Legacy typed params -> runtime handler params (single contract adapter).

The 135 workflow definitions use ``WorkflowDef.params_schema`` directly.  The
five legacy typed task types predate that contract, so their platform shape is
translated here into exactly the runtime handler models before persistence.
Routing/envelope keys (distribution, clearance, ...) are preserved for the
engine/distributor but are stripped by the sandbox before ``HandlerParams``
(``extra="forbid"``) validates the business keys.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from tidal.errors import ValidationError
from tidal.models import TaskType
from tidal.workflow import RESERVED_PARAM_KEYS, ROUTING_PARAM_KEYS

# Envelope keys never validated as handler business parameters.
ENVELOPE_PARAM_KEYS = frozenset(ROUTING_PARAM_KEYS) | frozenset(
    {
        "mcp_tools",
        "adoption_distribution",
        "document_preview",
        "preview",
        "subscription_id",
        # Original legacy business params preserved beside the runtime shape so
        # review/distribution can still resolve repo coordinates and prompts
        # (CodeDev: repo_url/instruction) after adaptation.
        "original_params",
    }
)


def _media_type(uri: str) -> str:
    suffix = Path(uri.split("?", 1)[0]).suffix.lower()
    return {
        ".md": "md",
        ".txt": "txt",
        ".pdf": "pdf",
        ".docx": "docx",
        ".xlsx": "xlsx",
        ".json": "json",
        ".yaml": "yaml",
        ".yml": "yaml",
    }.get(suffix, "txt")


_DOC_TEMPLATES = {
    "prd": "prd",
    "report": "prd",
    "manual": "runbook",
    "summary": "table_docs",
    "other": "prd",
}


def _source_name(uri: str, index: int) -> str:
    name = uri.rstrip("/").rsplit("/", 1)[-1]
    return name or f"source-{index}"


def _adapt_doc(params: Mapping[str, Any]) -> dict[str, Any]:
    uris = [str(uri) for uri in params.get("input_uris") or []]
    output_format = str(params.get("output_format") or "both")
    formats = {
        "md": ["md"],
        "docx": ["docx"],
        "both": ["md", "docx"],
    }.get(output_format, ["md"])
    language = (
        "en" if str(params.get("language") or "").lower().startswith("en") else "zh"
    )
    return {
        "template": _DOC_TEMPLATES.get(str(params.get("doc_kind") or "prd"), "prd"),
        "sources": [
            {
                "name": _source_name(uri, index),
                "uri": uri,
                "media_type": _media_type(uri),
            }
            for index, uri in enumerate(uris)
        ],
        "output_formats": formats,
        "language": language,
    }


_DATA_OPERATIONS = {
    "dedup": ["dedup"],
    "aggregate": ["aggregate"],
    "classify": ["classify"],
    "extract": ["extract"],
}
_UNSUPPORTED_TRANSFORMS = frozenset({"custom"})


def _adapt_data(params: Mapping[str, Any]) -> dict[str, Any]:
    transform = str(params.get("transform") or "dedup")
    if transform in _UNSUPPORTED_TRANSFORMS:
        raise ValidationError(
            f"transform {transform!r} is not executable by the runtime data handler; "
            "use dedup, aggregate, classify or extract"
        )
    uris = [str(uri) for uri in params.get("input_uris") or []]
    if not uris:
        raise ValidationError("data task requires at least one input_uri")
    output_format = str(params.get("output_format") or "jsonl")
    if output_format not in {"jsonl", "csv", "xlsx"}:
        raise ValidationError(
            f"output_format {output_format!r} is not executable by the runtime "
            "data handler; use jsonl, csv or xlsx"
        )
    operations = list(_DATA_OPERATIONS[transform])
    if transform in {"classify", "extract"}:
        # US-233/US-246: rows are customer/operations data.  Mask direct
        # identifiers before they can reach an LLM, a report or an export.
        operations.insert(0, "pii_mask")
    adapted: dict[str, Any] = {
        "operations": operations,
        "input_uri": uris[0],
        "output_format": output_format,
    }
    if transform == "classify":
        labels = [str(label) for label in params.get("labels") or []]
        if labels:
            adapted["classify"] = {"labels": labels}
    if transform == "extract":
        fields = [str(field) for field in params.get("extract_fields") or []]
        if fields:
            adapted["extract"] = {"fields": fields}
    return adapted


_REVIEW_TARGET_RULES: tuple[tuple[frozenset[str], str], ...] = (
    (frozenset({"sql", "query", "select", "join"}), "sql"),
    (frozenset({"sast", "secret", "vuln", "security"}), "sast"),
    (frozenset({"incident", "alert", "oncall"}), "incident"),
    (
        frozenset(
            {
                "contract",
                "liability",
                "payment",
                "ip",
                "confidentiality",
                "termination",
            }
        ),
        "contract",
    ),
    (frozenset({"permission", "role", "acl"}), "permission"),
)


def _review_target(rules: list[str]) -> str:
    words = {str(rule).strip().lower() for rule in rules}
    for candidates, target in _REVIEW_TARGET_RULES:
        if words & candidates:
            return target
    return "docs"


def _adapt_review(params: Mapping[str, Any]) -> dict[str, Any]:
    source_uri = str(params.get("source_uri") or "")
    if not source_uri:
        raise ValidationError("review task requires source_uri")
    rules = [str(rule) for rule in params.get("rules") or []]
    target = _review_target(rules)
    return {
        "target": target,
        "inputs": [{"kind": target, "uri": source_uri}],
        "severity_rules": "default",
        "include_evidence": True,
    }


def _adapt_code_dev(params: Mapping[str, Any]) -> dict[str, Any]:
    paths = [str(path) for path in params.get("paths") or []]
    repo_url = str(params.get("repo_url") or "")
    if not repo_url:
        raise ValidationError("code_dev task requires repo_url")
    adapted = {
        "mode": "unit_test_backfill",
        "repo": {"url": repo_url, "ref": str(params.get("ref") or "main")},
        "targets": paths or ["src"],
        "rules": [],
    }
    instruction = str(params.get("instruction") or "").strip()
    if instruction:
        adapted["instruction"] = instruction
    return adapted


def _adapt_code_eval(params: Mapping[str, Any]) -> dict[str, Any]:
    suite_uri = str(params.get("eval_suite_uri") or "")
    return {
        "suite": "model_eval" if suite_uri else "static_gate",
        "dataset_uri": suite_uri or None,
        "metrics": ["accuracy"],
    }


_ADAPTERS = {
    TaskType.DOC: _adapt_doc,
    TaskType.DATA: _adapt_data,
    TaskType.REVIEW: _adapt_review,
    TaskType.CODE_DEV: _adapt_code_dev,
    TaskType.CODE_EVAL: _adapt_code_eval,
}


def adapt_handler_params(
    task_type: TaskType | str, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Return runtime-handler parameters for a legacy typed submission."""

    resolved = task_type if isinstance(task_type, TaskType) else TaskType(task_type)
    business = {
        str(key): value
        for key, value in params.items()
        if str(key) not in ENVELOPE_PARAM_KEYS
        and str(key) not in RESERVED_PARAM_KEYS
    }
    adapter = _ADAPTERS.get(resolved)
    if adapter is None:  # pragma: no cover - TaskType is exhaustive
        return business
    return adapter(business)


def adapt_task_params(
    task_type: TaskType | str, params: Mapping[str, Any]
) -> dict[str, Any]:
    """Adapt business params while preserving envelope keys for distribution.

    The legacy runtime handler models use a different shape than the platform
    API (for example ``repo_url`` becomes ``repo.url``).  Review/distribution
    still need the original business fields, so they are preserved under
    ``original_params`` rather than being discarded by the adapter.  The
    sandbox strips this envelope key before ``HandlerParams(extra="forbid")``.
    """

    adapted = adapt_handler_params(task_type, params)
    adapted.update(
        {
            str(key): value
            for key, value in params.items()
            if str(key) in ENVELOPE_PARAM_KEYS and value not in (None, [], {})
        }
    )
    original = {
        str(key): value
        for key, value in params.items()
        if str(key) not in ENVELOPE_PARAM_KEYS
        and str(key) not in RESERVED_PARAM_KEYS
        and value not in (None, [], {})
    }
    if original:
        adapted["original_params"] = original
    return adapted


__all__ = [
    "ENVELOPE_PARAM_KEYS",
    "adapt_handler_params",
    "adapt_task_params",
]