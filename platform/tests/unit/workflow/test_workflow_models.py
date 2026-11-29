"""Domain-model tests for the shared workflow framework (spec 13 section 2)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from tests.unit.workflow.conftest import FIXED_NOW, make_step, make_workflow
from tidal.distribution import DistributionTarget
from tidal.errors import ValidationError
from tidal.models import TaskType
from tidal.workflow import (
    ContextRef,
    StepDef,
    StepResult,
    StepStatus,
    StepType,
    WorkflowDef,
    WorkflowRun,
    topological_order,
    validate_workflow_params,
)


def test_step_type_exposes_twelve_shared_and_domain() -> None:
    shared = {
        "fetch_context",
        "git_clone",
        "git_push",
        "mcp_call",
        "llm_infer",
        "code_run",
        "doc_transform",
        "data_query",
        "file_sync",
        "notify",
        "approval_gate",
        "artifact_collect",
    }
    assert {item.value for item in StepType} == shared | {"domain"}
    assert StepType.DOMAIN.value == "domain"


def test_stepdef_is_frozen() -> None:
    step = make_step()
    with pytest.raises(PydanticValidationError):
        step.id = "other"  # type: ignore[misc]


def test_stepdef_infers_shared_type_from_uses() -> None:
    step = StepDef(id="s1", uses="common.llm_infer")
    assert step.type is StepType.LLM_INFER
    assert step.uses == "common.llm_infer"


def test_stepdef_treats_unknown_uses_as_domain() -> None:
    step = StepDef.model_validate({"id": "s1", "uses": "misra_check_patch"})
    assert step.type is StepType.DOMAIN
    assert step.uses == "misra_check_patch"


def test_stepdef_accepts_rnd_aliases_and_text_checkpoint() -> None:
    step = StepDef.model_validate(
        {
            "id": "s2",
            "type": "code_run",
            "needs": ["s1"],
            "in": [{"name": "a"}],
            "out": ["stdout"],
            "ckpt": "per_branch",
            "retry": {"max": 1, "backoff": "exp"},
            "fan_out": "branches",
        }
    )
    assert step.depends_on == ["s1"]
    assert step.inputs == {"artifacts": [{"name": "a"}]}
    assert step.outputs == ["stdout"]
    assert step.checkpoint is True
    assert step.retry == 1
    assert step.fan_out == "branches"


def test_stepdef_normalises_retry_string_and_checkpoint_false() -> None:
    step = StepDef.model_validate(
        {"id": "s1", "uses": "notify", "retry": "3", "checkpoint": "false"}
    )
    assert step.retry == 3
    assert step.checkpoint is False


def test_domain_step_requires_uses() -> None:
    with pytest.raises(PydanticValidationError):
        StepDef(id="s1", type=StepType.DOMAIN)


def test_stepdef_rejects_negative_retry() -> None:
    with pytest.raises(PydanticValidationError):
        StepDef(id="s1", uses="notify", retry=-1)


def test_workflowdef_is_frozen() -> None:
    workflow = make_workflow()
    with pytest.raises(PydanticValidationError):
        workflow.id = "US-000"  # type: ignore[misc]


def test_topological_order_is_deterministic_and_respects_edges() -> None:
    steps = [
        make_step(id="a", uses="fetch_context"),
        make_step(id="b", uses="llm_infer", depends_on=["a"]),
        make_step(id="c", uses="notify", depends_on=["a"]),
        make_step(id="d", uses="artifact_collect", depends_on=["b", "c"]),
    ]
    assert topological_order(steps) == ["a", "b", "c", "d"]


def test_topological_order_rejects_cycles() -> None:
    steps = [
        make_step(id="a", uses="notify", depends_on=["b"]),
        make_step(id="b", uses="notify", depends_on=["a"]),
    ]
    with pytest.raises(ValidationError):
        topological_order(steps)
    with pytest.raises(PydanticValidationError):
        make_workflow(steps=steps)


def test_workflow_rejects_unknown_dependency() -> None:
    with pytest.raises(PydanticValidationError):
        make_workflow(
            steps=[make_step(id="s1", uses="notify", depends_on=["missing"])]
        )


def test_workflow_rejects_duplicate_step_ids() -> None:
    with pytest.raises(PydanticValidationError):
        make_workflow(
            steps=[
                make_step(id="s1", uses="notify"),
                make_step(id="s1", uses="notify"),
            ]
        )


def test_workflow_rejects_empty_steps() -> None:
    with pytest.raises(PydanticValidationError):
        make_workflow(steps=[])


def test_l4_forbids_export_distribution() -> None:
    with pytest.raises(PydanticValidationError):
        make_workflow(
            clearance="L4",
            distribution=[
                DistributionTarget(
                    kind="git_push", host="git.example", repo="org/r", branch="b"
                )
            ],
        )


def test_l4_allows_console_distribution() -> None:
    workflow = make_workflow(
        clearance="L4", distribution=[DistributionTarget(kind="console")]
    )
    assert workflow.clearance == "L4"


def test_workflow_additive_yaml_metadata_is_kept() -> None:
    workflow = make_workflow(
        domain_cell="rnd",
        priority="P0",
        window="rnd-default",
        checkpoint="step-level(per_branch)",
    )
    assert workflow.domain_cell == "rnd"
    assert workflow.priority == "P0"
    assert workflow.window == "rnd-default"


def test_context_ref_accepts_strings_and_exposes_scheme() -> None:
    ref = ContextRef.model_validate("mcp://gitlab/list_repos")
    assert ref.uri == "mcp://gitlab/list_repos"
    assert ref.scheme == "mcp"
    assert ref.optional is True
    snapshot = ContextRef(uri="snapshot:s3://bucket/input.tar")
    assert snapshot.scheme == "snapshot"


def test_context_ref_rejects_empty_uri() -> None:
    with pytest.raises(PydanticValidationError):
        ContextRef(uri="")


def test_workflow_run_is_frozen_and_uses_immutable_updates() -> None:
    workflow = make_workflow()
    run = WorkflowRun.initial("task-1", workflow, FIXED_NOW)
    assert set(run.step_states.values()) == {"pending"}
    updated = run.with_step_state("s1", "done", FIXED_NOW)
    assert run.step_states["s1"] == "pending"
    assert updated.step_states["s1"] == "done"
    assert updated.with_artifacts({"a": "uri://a"}, FIXED_NOW).artifacts == {
        "a": "uri://a"
    }
    with pytest.raises(PydanticValidationError):
        run.task_id = "other"  # type: ignore[misc]


def test_workflow_run_completion_helpers() -> None:
    workflow = make_workflow()
    run = WorkflowRun.initial("task-1", workflow, FIXED_NOW)
    assert not run.is_complete
    done = run.with_step_state("s1", "done", FIXED_NOW).with_step_state(
        "s2", "skipped", FIXED_NOW
    )
    assert done.is_complete
    assert done.failed_steps == ()


def test_step_result_helpers() -> None:
    assert StepResult.ok(outputs={"x": 1}).status is StepStatus.SUCCEEDED
    assert StepResult.retryable("boom").status is StepStatus.RETRYABLE
    assert StepResult.fatal("bad").status is StepStatus.FATAL
    assert StepResult.preempted().status is StepStatus.PREEMPTED
    suspended = StepResult.suspended({"approval_id": "a"})
    assert suspended.status is StepStatus.SUSPENDED
    assert suspended.detail["approval_id"] == "a"


def test_validate_params_accepts_declarative_schema() -> None:
    workflow = make_workflow(
        params_schema={
            "extends": "CommonEnvelope",
            "branches": {"type": "list[str]", "len": "2..4"},
            "severity": {
                "type": "enum",
                "values": ["blocker", "major", "minor"],
            },
            "dry_run": {"type": "bool", "default": False},
        }
    )
    params = {
        "project_space": "org/proj",
        "domain_cell": "rnd",
        "branches": ["main", "release"],
        "severity": "major",
    }
    assert validate_workflow_params(workflow, params) == params


@pytest.mark.parametrize(
    ("params", "fragment"),
    [
        ({"domain_cell": "rnd"}, "branches"),
        (
            {
                "project_space": "p",
                "domain_cell": "rnd",
                "branches": ["a"],
                "severity": "major",
                "surprise": 1,
            },
            "unknown",
        ),
        (
            {
                "project_space": "p",
                "domain_cell": "rnd",
                "branches": ["a", "b", "c", "d", "e"],
                "severity": "major",
            },
            "length",
        ),
        (
            {
                "project_space": "p",
                "domain_cell": "rnd",
                "branches": ["a", "b"],
                "severity": "critical",
            },
            "severity",
        ),
    ],
)
def test_validate_params_rejects_invalid_declarative_input(
    params: dict, fragment: str
) -> None:
    workflow = make_workflow(
        params_schema={
            "extends": "CommonEnvelope",
            "branches": {"type": "list[str]", "len": "2..4"},
            "severity": {"type": "enum", "values": ["blocker", "major"]},
        }
    )
    with pytest.raises(ValidationError, match=fragment):
        validate_workflow_params(workflow, params)


def test_validate_params_rejects_secrets() -> None:
    workflow = make_workflow(
        params_schema={"repo": {"type": "str"}, "token_budget": {"type": "int"}}
    )
    with pytest.raises(ValidationError, match="secret"):
        validate_workflow_params(
            workflow, {"repo": "r", "token_budget": 10}
        )


def test_validate_params_supports_json_schema() -> None:
    workflow = make_workflow(
        params_schema={
            "type": "object",
            "properties": {"repo": {"type": "string"}},
            "required": ["repo"],
            "additionalProperties": False,
        }
    )
    assert validate_workflow_params(workflow, {"repo": "r"}) == {"repo": "r"}
    with pytest.raises(ValidationError):
        validate_workflow_params(workflow, {})
    with pytest.raises(ValidationError):
        validate_workflow_params(workflow, {"repo": 1})


def test_validate_params_allows_workflow_id_reservation() -> None:
    workflow = make_workflow(
        params_schema={"type": "object", "additionalProperties": False}
    )
    assert validate_workflow_params(
        workflow, {"workflow_id": "US-999"}
    ) == {"workflow_id": "US-999"}


def test_task_type_is_required() -> None:
    with pytest.raises(PydanticValidationError):
        WorkflowDef(
            id="US-1",
            title="t",
            steps=[make_step(id="s1", uses="notify")],
        )
    assert TaskType.CODE_EVAL in TaskType