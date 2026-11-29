"""Seed template catalog: five platform defaults + six zero-code templates."""

from __future__ import annotations

from typing import Any

_DOC_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "input_uris": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 100,
        },
        "doc_kind": {"enum": ["prd", "report", "manual", "summary", "other"]},
        "output_format": {"enum": ["md", "docx", "both"]},
        "language": {"type": "string", "maxLength": 20},
    },
    "required": ["input_uris"],
}
_REVIEW_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "source_uri": {"type": "string"},
        "rules": {"type": "array", "items": {"type": "string"}, "minItems": 1},
        "output_format": {"enum": ["md", "json", "both"]},
        # Held back until adoption (Spec 15 §1); template path must accept it.
        "adoption_distribution": {
            "type": "array",
            "items": {"type": "object"},
            "maxItems": 10,
        },
    },
    "required": ["source_uri"],
}
_DATA_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "input_uris": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 100,
        },
        "transform": {"enum": ["dedup", "classify", "aggregate", "extract", "custom"]},
        "output_format": {"enum": ["jsonl", "csv", "xlsx", "parquet"]},
        "read_only": {"type": "boolean"},
    },
    "required": ["input_uris"],
}
_CODE_DEV_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "repo_url": {"type": "string"},
        "ref": {"type": "string"},
        "paths": {"type": "array", "items": {"type": "string"}},
        "instruction": {"type": "string"},
        "test_command": {"type": "string"},
    },
    "required": ["repo_url", "instruction"],
}
_CODE_EVAL_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "repo_url": {"type": "string"},
        "ref": {"type": "string"},
        "eval_suite_uri": {"type": "string"},
        "command": {"type": "string"},
        "timeout_s": {"type": "integer"},
    },
    "required": ["repo_url", "eval_suite_uri", "command"],
}

SEED_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "name": "code-dev-default",
        "display_name": "代码开发（默认）",
        "task_type": "code_dev",
        "scope": "platform",
        "params_schema": _CODE_DEV_SCHEMA,
        "defaults": {},
        "checkpoint_unit": "file",
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 3600,
    },
    {
        "name": "code-eval-default",
        "display_name": "代码评测（默认）",
        "task_type": "code_eval",
        "scope": "platform",
        "params_schema": _CODE_EVAL_SCHEMA,
        "defaults": {},
        "checkpoint_unit": "shard",
        "est_cpu": 4.0,
        "est_mem_gb": 8.0,
        "est_duration_s": 7200,
    },
    {
        "name": "review-default",
        "display_name": "代码/文档审查（默认）",
        "task_type": "review",
        "scope": "platform",
        "params_schema": _REVIEW_SCHEMA,
        "defaults": {"output_format": "both"},
        "checkpoint_unit": "file",
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
    {
        "name": "doc-default",
        "display_name": "文档处理（默认）",
        "task_type": "doc",
        "scope": "platform",
        "params_schema": _DOC_SCHEMA,
        "defaults": {"output_format": "both", "language": "zh-CN"},
        "checkpoint_unit": "file",
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
    {
        "name": "data-default",
        "display_name": "数据处理（默认）",
        "task_type": "data",
        "scope": "platform",
        "params_schema": _DATA_SCHEMA,
        "defaults": {"read_only": True},
        "checkpoint_unit": "shard",
        "est_cpu": 4.0,
        "est_mem_gb": 8.0,
        "est_duration_s": 1800,
    },
    {
        "name": "prd-structure",
        "display_name": "PRD 结构化",
        "task_type": "doc",
        "scope": "platform",
        "params_schema": _DOC_SCHEMA,
        "defaults": {"doc_kind": "prd", "output_format": "both"},
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
    {
        "name": "weekly-report-merge",
        "display_name": "多项目周报汇总",
        "task_type": "doc",
        "scope": "platform",
        "params_schema": _DOC_SCHEMA,
        "defaults": {"doc_kind": "report", "output_format": "both"},
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
    {
        "name": "ticket-classify",
        "display_name": "工单归类",
        "task_type": "data",
        "scope": "platform",
        "params_schema": _DATA_SCHEMA,
        "defaults": {"transform": "classify", "output_format": "xlsx"},
        "est_cpu": 4.0,
        "est_mem_gb": 8.0,
        "est_duration_s": 1800,
    },
    {
        "name": "contract-diff",
        "display_name": "合同条款偏离清单",
        "task_type": "review",
        "scope": "platform",
        "params_schema": _REVIEW_SCHEMA,
        "defaults": {
            "rules": ["liability", "payment", "ip", "confidentiality", "termination"]
        },
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
    {
        "name": "expense-precheck",
        "display_name": "报销单合规预审",
        "task_type": "review",
        "scope": "platform",
        "params_schema": _REVIEW_SCHEMA,
        "defaults": {
            "rules": ["over_limit", "missing_invoice", "duplicate", "unclear_reason"]
        },
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
    {
        "name": "doc-link-audit",
        "display_name": "文档站死链巡检",
        "task_type": "review",
        "scope": "platform",
        "params_schema": _REVIEW_SCHEMA,
        "defaults": {"rules": ["dead_link", "anchor", "term_consistency"]},
        "est_cpu": 2.0,
        "est_mem_gb": 4.0,
        "est_duration_s": 1800,
    },
)
