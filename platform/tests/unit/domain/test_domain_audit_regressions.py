"""Regression tests for the 2026-11-23 domain audit (P0-P3).

Each test names the audit item it pins down so a future refactor cannot
silently reintroduce the defect.
"""

from __future__ import annotations

from datetime import UTC, datetime, time, timedelta

import pytest
from pydantic import ValidationError as PydanticValidationError

from tests.conftest import FIXED_NOW, make_task
from tidal.audit import compute_audit_hash
from tidal.calendar import Override, TidalCalendar
from tidal.config import TidalSettings
from tidal.distribution import DistributionRecord, DistributionTarget, SettlementRecord
from tidal.errors import ValidationError
from tidal.headroom import Hysteresis
from tidal.models import (
    GENESIS_HASH,
    AuditEntry,
    TaskType,
    Tenant,
    TenantQuota,
)
from tidal.org import DataLevel
from tidal.scheduling_policy import VolumeControl
from tidal.selfservice import PersonalAccessToken
from tidal.sovereignty import (
    DATA_CLASS_METADATA,
    LEVEL_ALLOWED_ZONES,
    DataClass,
    Zone,
    check_flow,
)
from tidal.statemachine import TaskState
from tidal.workflow import (
    StepDef,
    WorkflowDef,
    validate_workflow_params,
)

NOW = FIXED_NOW


# --- P2-11: retry requeue resets queue metadata ---------------------------


def test_retry_from_terminal_resets_queued_at_error_and_result() -> None:
    failed = make_task(
        state=TaskState.FAILED,
        queued_at=NOW - timedelta(hours=5),
        started_at=NOW - timedelta(hours=4),
        finished_at=NOW - timedelta(hours=1),
        error="boom",
        result_uri="s3://stale/result",
    )
    retried, event = failed.transition(
        TaskState.QUEUED, NOW, reason="retry", actor="scheduler"
    )
    assert retried.queued_at == NOW
    assert retried.error is None
    assert retried.result_uri is None
    assert retried.finished_at is None
    assert event.to_state is TaskState.QUEUED


def test_first_queue_keeps_queued_at_idempotent() -> None:
    draft = make_task()
    queued, _ = draft.transition(TaskState.QUEUED, NOW)
    again = queued.model_copy(update={"state": TaskState.QUEUED})
    assert queued.queued_at == NOW
    assert again.queued_at == NOW


def test_memory_repo_rejects_conflicting_equal_timestamp_transition() -> None:
    import asyncio

    from tidal.adapters.memory import MemoryTaskRepo

    async def scenario() -> None:
        repo = MemoryTaskRepo()
        queued = make_task(state=TaskState.QUEUED, queued_at=NOW)
        await repo.save(queued)
        admitted, _ = queued.transition(TaskState.ADMITTED, NOW)
        await repo.save(admitted)
        # A second writer that read QUEUED at the same timestamp would
        # otherwise clobber the ADMITTED row (audit P2-4).
        from tidal.errors import Conflict

        with pytest.raises(Conflict):
            await repo.save(queued.transition(TaskState.EXPIRED, NOW)[0])

    asyncio.run(scenario())


# --- P2-12: naive timestamps rejected at model construction ---------------


def test_naive_task_timestamps_are_rejected() -> None:
    with pytest.raises(PydanticValidationError):
        make_task(created_at=datetime(2026, 11, 20, 12, 0))  # noqa: DTZ001


def test_naive_distribution_and_settlement_timestamps_are_rejected() -> None:
    target = DistributionTarget(kind="console")
    with pytest.raises(PydanticValidationError):
        DistributionRecord(
            id="d-1",
            task_id="t-1",
            owner_uid="u-1",
            target=target,
            created_at=datetime(2026, 11, 20),  # noqa: DTZ001
            updated_at=NOW,
        )
    with pytest.raises(PydanticValidationError):
        SettlementRecord(
            id="s-1",
            tenant_id="t-1",
            period="2026-11",
            cpu_hours=1.0,
            tokens=1,
            task_count=1,
            amount=1,
            created_at=NOW,
            updated_at=datetime(2026, 11, 20),  # noqa: DTZ001
        )


def test_naive_pat_expiry_is_rejected() -> None:
    with pytest.raises(PydanticValidationError):
        PersonalAccessToken(
            id="p-1",
            owner_uid="u-1",
            name="pat",
            token_hash="h",
            expires_at=datetime(2026, 11, 20),  # noqa: DTZ001
            created_at=NOW,
        )


# --- P2-5: calendar default window matches settings -----------------------


def test_default_2026_window_matches_settings() -> None:
    settings = TidalSettings()
    calendar = TidalCalendar.default_2026()
    assert calendar.weekday_windows == tuple(settings.parse_weekday_window())
    assert calendar.weekday_windows == ((time(18, 0), time(8, 0)),)


def test_calendar_opens_at_18_local() -> None:
    calendar = TidalCalendar.default_2026(tz="Asia/Shanghai")
    # 17:59 Shanghai is closed; 18:00 opens (2026-11-20 is a Friday).
    assert calendar.is_open(datetime(2026, 11, 20, 9, 59, tzinfo=UTC)) is False
    assert calendar.is_open(datetime(2026, 11, 20, 10, 0, tzinfo=UTC)) is True


# --- P3-1: forced override has no future transition -----------------------


def test_forced_override_next_transition_is_far_future() -> None:
    calendar = TidalCalendar.default_2026(override=Override.FORCE_CLOSED)
    assert calendar.next_transition(NOW) == datetime.max.replace(tzinfo=UTC)


# --- P3-2: NaN headroom closes rather than holds the gate -----------------


def test_hysteresis_non_finite_headroom_fails_closed() -> None:
    gate = Hysteresis()
    for _ in range(3):
        gate.update(0.5, True)
    assert gate.state == "admittable"
    gate.update(float("nan"), True)
    gate.update(float("nan"), True)
    assert gate.state == "paused"


# --- P3-4: audit payload must be pure JSON --------------------------------


def test_audit_payload_must_be_json_serializable() -> None:
    entry = AuditEntry(
        entry_id="e-1",
        actor="u-1",
        action="x",
        payload={"when": datetime(2026, 11, 20, tzinfo=UTC)},
        ts=NOW,
    )
    with pytest.raises(ValidationError):
        compute_audit_hash(GENESIS_HASH, entry)


# --- P3-5: config and policy validators raise pydantic errors -------------


def test_scheduling_policy_naive_updated_at_is_a_pydantic_error() -> None:
    from tidal.scheduling_policy import SchedulingPolicy

    with pytest.raises(PydanticValidationError):
        SchedulingPolicy(updated_at=datetime(2026, 11, 20))  # noqa: DTZ001


# --- P3-7: metadata zones match the hard-flow matrix ----------------------


@pytest.mark.parametrize("entry", DATA_CLASS_METADATA)
def test_data_class_metadata_matches_allowed_zones(entry: dict) -> None:
    expected = sorted(zone.value for zone in LEVEL_ALLOWED_ZONES[entry["level"]])
    assert sorted(entry["allowed_zones"]) == expected


# --- P3-10: global resume keeps draining other paused tenants ------------


def test_volume_global_resume_keeps_drain_when_tenants_paused() -> None:
    volume = VolumeControl().pause(drain=True).pause(
        tenant_id="t-1", drain=True
    )
    paused = volume.pause(tenant_id="t-1")
    resumed = paused.resume()
    assert resumed.global_paused is False
    assert resumed.paused_tenants == ("t-1",)
    assert resumed.drain_on_pause is True
    assert paused.resume(tenant_id="t-1").drain_on_pause is False


# --- P2-14: same-zone export-controlled flow ------------------------------


class _FlowSubject:
    def __init__(self, *, licenses: frozenset[str] = frozenset()) -> None:
        self.uid = "u-1"
        self.bu = "bu-auto"
        self.clearance = DataLevel.L3
        self.projects = frozenset({"p-1"})
        self.status = "active"
        self.export_license_ids = licenses


def test_export_controlled_same_zone_requires_license_but_not_z3() -> None:
    src = DataClass(
        level=DataLevel.L3,
        zone=Zone.Z2,
        owner_bu="bu-auto",
        export_controlled=True,
    )
    denied = check_flow(src, Zone.Z2, _FlowSubject())
    assert denied.allowed is False and denied.hard_deny is True
    licensed = check_flow(src, Zone.Z2, _FlowSubject(licenses=frozenset({"ECCN-1"})))
    assert licensed.allowed is True
    # Crossing zones is still an export and must land in Z3.
    cross = check_flow(src, Zone.Z1, _FlowSubject(licenses=frozenset({"ECCN-1"})))
    assert cross.allowed is False and cross.hard_deny is True


# --- P2-16 / workflow-security P0-7 / P2-4 -------------------------------


def _workflow(**overrides) -> WorkflowDef:
    data = {
        "id": "wf-1",
        "title": "t",
        "task_type": TaskType.REVIEW,
        "steps": [StepDef(id="s1", type="notify")],
    }
    data.update(overrides)
    return WorkflowDef(**data)


def test_l4_workflow_rejects_export_step_types() -> None:
    with pytest.raises(ValueError, match="git_push"):
        _workflow(
            clearance="L4",
            steps=[StepDef(id="s1", type="git_push")],
        )
    _workflow(clearance="L3", steps=[StepDef(id="s1", type="git_push")])


def test_submission_params_cannot_override_routing_fields() -> None:
    workflow = _workflow(params_schema={"type": "object"})
    for key in ("distribution", "context_refs", "data_level", "zone", "clearance"):
        with pytest.raises(ValidationError, match="routing"):
            validate_workflow_params(workflow, {key: []})


def test_declarative_schema_checks_list_bounds_and_enum_items() -> None:
    workflow = _workflow(
        params_schema={
            "branches": {"type": "list[str]", "min_items": 2, "max_items": 3},
            "levels": {
                "type": "list[enum]",
                "values": ["L1", "L2", "L3"],
            },
            "severity": {"type": "enum", "values": ["major", "minor"]},
        }
    )
    validate_workflow_params(
        workflow,
        {"branches": ["a", "b"], "levels": ["L1"], "severity": "major"},
    )
    with pytest.raises(ValidationError, match="fewer than"):
        validate_workflow_params(
            workflow,
            {"branches": ["a"], "levels": ["L1"], "severity": "major"},
        )
    with pytest.raises(ValidationError, match="more than"):
        validate_workflow_params(
            workflow,
            {
                "branches": ["a", "b", "c", "d"],
                "levels": ["L1"],
                "severity": "major",
            },
        )
    with pytest.raises(ValidationError, match="levels"):
        validate_workflow_params(
            workflow,
            {"branches": ["a", "b"], "levels": ["L9"], "severity": "major"},
        )
    with pytest.raises(ValidationError, match="severity"):
        validate_workflow_params(
            workflow,
            {"branches": ["a", "b"], "levels": ["L1"], "severity": "nope"},
        )


def test_workflow_run_skipped_is_not_success() -> None:
    from tidal.workflow import WorkflowRun

    workflow = _workflow(steps=[StepDef(id="s1", type="notify")])
    run = WorkflowRun.initial("t-1", workflow, NOW)
    done = run.with_step_state("s1", "done", NOW)
    skipped = run.with_step_state("s1", "skipped", NOW)
    assert done.is_complete and done.is_successful
    assert skipped.is_complete and not skipped.is_successful


# --- P0-2/P0-3 domain-model persistence prerequisites ---------------------


def test_tenant_quota_and_governance_fields_are_part_of_the_model() -> None:
    tenant = Tenant(
        id="t-1",
        owner_uid="u-1",
        display_name="Tenant",
        kind="org_unit",
        namespace="tidal-bu-auto",
        quota=TenantQuota(storage_gb=10.0, mcp_calls_per_day=5, egress_gb=2.0),
        org_unit_id="bu-1",
        bu="bu-auto",
        data_domain="battery",
        sovereignty_profile="airgap_b",
        created_at=NOW,
    )
    assert tenant.org_unit_id == "bu-1"
    assert tenant.quota.storage_gb == 10.0


def test_task_with_governance_roundtrips_classification() -> None:
    task = make_task()
    updated = task.with_governance(
        org_unit_id="bu-1",
        project_id="p-1",
        data_level="L3",
        zone="Z2",
        now=NOW,
    )
    assert updated.data_level is DataLevel.L3
    assert updated.org_unit_id == "bu-1"
    assert updated.project_id == "p-1"
    assert updated.zone == "Z2"
    assert updated.params == task.params