"""WorkflowDef params_schema is the single submission contract."""

from __future__ import annotations

import pytest

from services.apiserver.handler_contract import (
    adapt_handler_params,
    adapt_task_params,
)
from services.apiserver.settings import APISettings
from services.apiserver.template_support import (
    WorkflowCatalog,
    configure_workflow_catalog,
    console_schema,
    default_workflow_root,
    example_params,
    get_workflow_catalog,
)
from tidal.errors import NotFound, ValidationError


def test_production_workflow_dir_setting_loads_the_135_bundle():
    root = default_workflow_root()
    assert root is not None
    settings = APISettings(workflow_dir=str(root))
    assert settings.workflow_dir == str(root)
    configure_workflow_catalog(settings.workflow_dir)
    try:
        catalog = get_workflow_catalog()
        assert len(catalog) == 150
        assert len([item for item in catalog.list() if item.id.startswith("US-")]) == 149
    finally:
        # Restore the auto-resolved repository/mount root for other tests.
        configure_workflow_catalog(None)


def test_misconfigured_workflow_dir_fails_closed():
    configure_workflow_catalog("/nonexistent/tidal/workflows")
    try:
        assert len(get_workflow_catalog()) == 0
    finally:
        configure_workflow_catalog(None)


def test_catalog_load_from_missing_directory_is_empty(tmp_path):
    catalog = WorkflowCatalog.load(tmp_path / "missing")
    assert len(catalog) == 0
    assert catalog.catalog() == []


def test_unknown_workflow_is_not_found():
    catalog = get_workflow_catalog()
    with pytest.raises(NotFound, match="unknown workflow"):
        catalog.get("US-999")


def test_declarative_schema_converts_to_console_shape():
    schema = {
        "extends": "CommonEnvelope",
        "branches": {"type": "list[str]", "min": 2},
        "mode": {"type": "enum", "values": ["a", "b"], "default": "a"},
        "threshold": {"type": "float", "minimum": 0.5},
        "note": {"type": "str", "optional": True},
    }
    converted = console_schema(schema)
    assert converted["type"] == "object"
    assert converted["required"] == ["branches", "threshold"]
    assert converted["properties"]["branches"]["type"] == "array"
    assert converted["properties"]["branches"]["minItems"] == 2
    assert converted["properties"]["mode"]["enum"] == ["a", "b"]
    assert converted["properties"]["threshold"]["type"] == "number"


def test_example_params_cover_json_schema_arrays_and_objects():
    schema = {
        "type": "object",
        "required": ["branches", "nested"],
        "properties": {
            "branches": {
                "type": "array",
                "minItems": 2,
                "items": {"type": "string"},
            },
            "nested": {
                "type": "object",
                "properties": {"name": {"type": "string"}},
                "required": ["name"],
            },
            "count": {"type": "integer", "minimum": 7},
        },
    }
    example = example_params(schema)
    assert example["branches"] == ["sample", "sample"]
    assert example["nested"] == {"name": "sample"}
    # Non-required fields without defaults are left for the user.
    assert "count" not in example
    with_default = example_params(
        {"type": "object", "properties": {"count": {"type": "integer", "default": 9}}}
    )
    assert with_default["count"] == 9


def test_submission_rejects_undeclared_distribution_and_bad_context_refs():
    catalog = get_workflow_catalog()
    params = {
        **catalog.entry(catalog.get("US-333"))["example_params"],
        "distribution": [{"kind": "git_push"}],
    }
    with pytest.raises(ValidationError, match="not declared"):
        catalog.validate_submission("US-333", params)
    bad_ref = catalog.entry(catalog.get("US-333"))["example_params"]
    with pytest.raises(ValidationError, match="context ref scheme"):
        catalog.validate_submission(
            "US-333", {**bad_ref, "context_refs": ["ftp://secret"]}
        )


def test_submission_rejects_server_resolved_param_overrides():
    catalog = get_workflow_catalog()
    example = catalog.entry(catalog.get("US-333"))["example_params"]
    for key in ("owner_uid", "tenant_id", "task_type", "zone"):
        with pytest.raises(ValidationError, match="server-resolved"):
            catalog.validate_submission("US-333", {**example, key: "x"})


def test_bare_distribution_kind_is_completed_from_submission():
    catalog = get_workflow_catalog()
    workflow = catalog.get("US-410")
    example = catalog.entry(workflow)["example_params"]
    target = {
        "kind": "file_sync",
        "path_prefix": "users/u1/reports",
    }
    submission = catalog.validate_submission(
        "US-410", {**example, "distribution": [target]}
    )
    assert submission.distribution[-1]["kind"] == "file_sync"
    assert submission.distribution[-1]["path_prefix"] == "users/u1/reports"


def test_bare_file_sync_defaults_to_adoption_prefix():
    """Q14: a workflow-declared file_sync works without hand-entered details."""

    catalog = get_workflow_catalog()
    example = catalog.entry(catalog.get("US-410"))["example_params"]
    submission = catalog.validate_submission("US-410", example)
    target = submission.distribution[-1]
    assert target["kind"] == "file_sync"
    assert target["path_prefix"] == "adopted/US-410"


def test_bare_git_push_defaults_to_mr_from_repo_params():
    """Q4: code workflows default to an MR inferred from repo coordinates."""

    catalog = get_workflow_catalog()
    example = catalog.entry(catalog.get("US-407"))["example_params"]
    submission = catalog.validate_submission("US-407", example)
    target = submission.distribution[-1]
    assert target["kind"] == "git_push"
    assert target["host"] == "git.internal"
    assert target["repo"] == "team/repo"
    assert target["branch"] == "main"
    assert target["create_mr"] is True


def test_bare_distribution_kind_requires_details_when_not_inferable():
    catalog = get_workflow_catalog()
    example = catalog.entry(catalog.get("US-412"))["example_params"]
    with pytest.raises(ValidationError, match="requires git_push"):
        catalog.validate_submission("US-412", example)


def test_workflow_requested_clearance_floor_is_enforced():
    catalog = get_workflow_catalog()
    example = catalog.entry(catalog.get("US-401"))["example_params"]
    with pytest.raises(ValidationError, match="must not be lower"):
        catalog.validate_submission(
            "US-401", example, requested_clearance="L2"
        )
    higher = catalog.validate_submission(
        "US-401", example, requested_clearance="L4"
    )
    assert higher.clearance == "L4"


def _dummy_distribution(kind: str) -> dict:
    if kind == "git_push":
        return {
            "kind": "git_push",
            "host": "git.example.com",
            "repo": "org/repo",
            "branch": "main",
            "create_mr": True,
        }
    if kind == "file_sync":
        return {"kind": "file_sync", "path_prefix": "users/u1/out"}
    return {"kind": "webhook", "webhook_url": "https://hooks.example.com/x"}


def test_every_workflow_example_params_satisfy_its_own_schema():
    """135 story definitions (+ wedge) are submittable through one contract."""

    catalog = get_workflow_catalog()
    assert len(catalog) == 150
    for workflow in catalog.list():
        entry = catalog.entry(workflow)
        params = dict(entry["example_params"])
        supplied = [
            _dummy_distribution(kind)
            for kind in entry["distribution_kinds"]
            if kind in {"git_push", "file_sync", "webhook"}
            and workflow.clearance != "L4"
        ]
        if supplied:
            params["distribution"] = supplied
        submission = catalog.validate_submission(workflow.id, params)
        assert submission.params["workflow_id"] == workflow.id
        assert submission.clearance in {"L1", "L2", "L3", "L4"}


def test_adapt_task_params_preserves_only_non_empty_envelope_keys():
    adapted = adapt_task_params(
        "doc",
        {
            "input_uris": ["s3://tidal-artifacts/t1/a.md"],
            "doc_kind": "prd",
            "distribution": [],
            "context_refs": [],
            "mcp_tools": [],
            "subscription_id": "sub-1",
        },
    )
    assert adapted["template"] == "prd"
    assert "distribution" not in adapted
    assert adapted["subscription_id"] == "sub-1"


def test_unsupported_data_transform_fails_fast():
    with pytest.raises(ValidationError, match="not executable"):
        adapt_handler_params(
            "data",
            {
                "input_uris": ["s3://tidal-artifacts/t1/a.csv"],
                "transform": "custom",
            },
        )


def test_classify_and_extract_transforms_adapt_to_runtime_operations():
    classified = adapt_handler_params(
        "data",
        {
            "input_uris": ["s3://tidal-artifacts/t1/tickets.csv"],
            "transform": "classify",
            "output_format": "xlsx",
            "labels": ["账务", "故障"],
        },
    )
    assert classified["operations"] == ["pii_mask", "classify"]
    assert classified["output_format"] == "xlsx"
    assert classified["classify"] == {"labels": ["账务", "故障"]}

    extracted = adapt_handler_params(
        "data",
        {
            "input_uris": ["s3://tidal-artifacts/t1/tickets.csv"],
            "transform": "extract",
            "extract_fields": ["email", "amount"],
        },
    )
    assert extracted["operations"] == ["pii_mask", "extract"]
    assert extracted["extract"] == {"fields": ["email", "amount"]}


def test_review_rule_family_selects_runtime_target():
    adapted = adapt_handler_params(
        "review",
        {
            "source_uri": "s3://tidal-artifacts/t1/a.diff",
            "rules": ["dead_link", "anchor"],
        },
    )
    assert adapted["target"] == "docs"
    assert adapted["inputs"][0]["kind"] == "docs"