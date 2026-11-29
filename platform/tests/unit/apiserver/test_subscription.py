"""Periodic subscriptions: CRUD, owner isolation, cron due-triggering."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from services.apiserver.auth.jwt import Principal
from services.apiserver.services.subscription_service import (
    PERIODIC_STORY_PRESETS,
    SubscriptionScheduler,
    SubscriptionService,
)
from tidal.adapters.subscription import MemorySubscriptionStore
from tidal.errors import NotFound, ValidationError


class FakeSubmitter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail_with: Exception | None = None

    async def submit(self, **kwargs: Any):
        self.calls.append(kwargs)
        if self.fail_with is not None:
            raise self.fail_with
        return SimpleNamespace(task=SimpleNamespace(id=f"task-{len(self.calls)}"))


async def _tenant_lookup(tenant_id: str):
    return object() if tenant_id in {"t1", "t2"} else None


def _principal(uid: str = "u1", tenant: str = "t1", role: str = "employee") -> Principal:
    return Principal(uid=uid, tenant_id=tenant, role=role)


def _service(
    clock,
    submitter: FakeSubmitter | None = None,
    *,
    store: MemorySubscriptionStore | None = None,
) -> tuple[SubscriptionService, FakeSubmitter]:
    fake = submitter or FakeSubmitter()
    service = SubscriptionService(
        store or MemorySubscriptionStore(),
        submit=fake.submit,
        clock=clock.now,
        tenant_lookup=_tenant_lookup,
    )
    return service, fake


async def test_create_subscription_uses_preset_defaults(clock) -> None:
    service, _ = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-210",
        params={"rules": ["dead_link"]},
    )
    assert record.workflow_id == "US-210"
    assert record.cron == "0 22 * * 0"
    assert record.timezone == "Asia/Shanghai"
    assert record.task_type == "review"
    assert record.owner_uid == "u1"
    assert record.tenant_id == "t1"
    assert record.enabled is True
    assert record.params == {"rules": ["dead_link"]}
    # 2026-11-22 22:00 Asia/Shanghai == 14:00 UTC; clock is Friday 13:00 UTC.
    assert record.next_run_at == datetime(2026, 11, 22, 14, 0, tzinfo=UTC)


async def test_create_subscription_explicit_fields_and_tenant_check(clock) -> None:
    service, _ = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="custom-weekly",
        cron="0 9 * * 1",
        timezone="UTC",
        task_type="doc",
        title="Custom weekly",
        params={"input_uris": ["s3://tidal-artifacts/t1/x"]},
    )
    assert record.task_type == "doc" and record.title == "Custom weekly"
    assert record.next_run_at == datetime(2026, 11, 23, 9, 0, tzinfo=UTC)
    assert record.next_run_at > clock.now()
    with pytest.raises(NotFound):
        await service.create(
            principal=_principal(),
            tenant_id="missing",
            workflow_id="custom",
            cron="0 9 * * 1",
        )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"workflow_id": "custom", "cron": "bad cron"},
        {"workflow_id": "custom", "cron": "0 9 * * 1", "timezone": "Mars/Base"},
        {"workflow_id": "custom", "cron": None},
        {"workflow_id": "custom", "cron": "0 9 * * 1", "task_type": "nope"},
        {"workflow_id": "custom", "cron": "0 9 * * 1", "params": {"tenant_id": "t2"}},
        {
            "workflow_id": "custom",
            "cron": "0 9 * * 1",
            "params": {"subscription_id": "other"},
        },
        {
            "workflow_id": "custom",
            "cron": "0 9 * * 1",
            "params": {"workflow_id": "other"},
        },
        {"workflow_id": "x" * 65, "cron": "0 9 * * 1"},
        {"workflow_id": "bad:id", "cron": "0 9 * * 1"},
        {"workflow_id": "custom", "cron": "0 9 * * 1", "title": "x" * 201},
        {"workflow_id": "custom", "cron": "0 9 * * 1", "params": ["x"]},
        {"workflow_id": "custom", "cron": "0 9 * * 1", "enabled": "yes"},
    ],
)
async def test_create_rejects_invalid_input(clock, kwargs) -> None:
    service, _ = _service(clock)
    with pytest.raises(ValidationError):
        await service.create(principal=_principal(), tenant_id="t1", **kwargs)


async def test_owner_and_tenant_isolation(clock) -> None:
    service, _ = _service(clock)
    first = await service.create(
        principal=_principal("u1", "t1"),
        tenant_id="t1",
        workflow_id="US-246",
    )
    other = await service.create(
        principal=_principal("u2", "t1"),
        tenant_id="t1",
        workflow_id="US-246",
    )
    assert [item.id for item in await service.list_subscriptions(principal=_principal("u1", "t1"))] == [
        first.id
    ]
    assert [item.id for item in await service.list_subscriptions(principal=_principal("u2", "t1"))] == [
        other.id
    ]
    assert await service.list_subscriptions(principal=_principal("u1", "t2")) == []
    with pytest.raises(NotFound):
        await service.get(principal=_principal("u2", "t1"), subscription_id=first.id)
    with pytest.raises(NotFound):
        await service.update(
            principal=_principal("u2", "t1"),
            subscription_id=first.id,
            changes={"enabled": False},
        )
    with pytest.raises(NotFound):
        await service.delete(
            principal=_principal("u2", "t1"), subscription_id=first.id
        )
    # The owner can still read it after the failed cross-owner attempts.
    assert (await service.get(principal=_principal("u1", "t1"), subscription_id=first.id)).id == first.id


async def test_update_recomputes_schedule_and_supports_disable_enable(clock) -> None:
    service, _ = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="custom",
        cron="0 9 * * 1",
        timezone="UTC",
        task_type="doc",
    )
    updated = await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={"cron": "0 10 * * 2", "title": "Moved"},
    )
    assert updated.title == "Moved"
    assert updated.next_run_at == datetime(2026, 11, 24, 10, 0, tzinfo=UTC)
    disabled = await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={"enabled": False},
    )
    assert disabled.enabled is False and disabled.next_run_at is None
    enabled = await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={"enabled": True},
    )
    assert enabled.enabled is True and enabled.next_run_at == datetime(
        2026, 11, 24, 10, 0, tzinfo=UTC
    )
    with pytest.raises(ValidationError):
        await service.update(
            principal=_principal(),
            subscription_id=record.id,
            changes={"cron": "not a cron"},
        )
    with pytest.raises(ValidationError):
        await service.update(
            principal=_principal(),
            subscription_id=record.id,
            changes={"unknown": 1},
        )


async def test_trigger_due_submits_once_and_advances_schedule(clock) -> None:
    service, fake = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
        params={"input_uris": ["s3://tidal-artifacts/t1/in.csv"]},
    )
    assert record.next_run_at == datetime(2026, 11, 20, 13, 1, tzinfo=UTC)
    clock.set(record.next_run_at - timedelta(seconds=1))
    before = await service.trigger_due()
    assert before["submitted"] == [] and fake.calls == []
    clock.set(record.next_run_at)
    first = await service.trigger_due()
    assert first["submitted"] == [
        {"subscription_id": record.id, "task_id": "task-1"}
    ]
    assert len(fake.calls) == 1
    call = fake.calls[0]
    assert call["principal"].uid == "u1"
    assert call["tenant_id"] == "t1"
    assert call["request"].workflow_id == "US-247"
    assert call["request"].params["subscription_id"] == record.id
    assert call["request"].task_type.value == "data"
    assert call["idempotency_key"].startswith(f"sub-{record.id}-")
    second = await service.trigger_due()
    assert second["submitted"] == [] and len(fake.calls) == 1
    stored = await service.get(principal=_principal(), subscription_id=record.id)
    assert stored.last_task_id == "task-1"
    assert stored.run_count == 1
    assert stored.next_run_at == datetime(2026, 11, 20, 13, 2, tzinfo=UTC)


async def test_trigger_due_isolates_failures_and_advances(clock) -> None:
    service, fake = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
    )
    fake.fail_with = ValidationError("params_invalid")
    clock.set(record.next_run_at)
    report = await service.trigger_due()
    assert report["submitted"] == []
    assert report["failed"] == [
        {"subscription_id": record.id, "error": "params_invalid"}
    ]
    stored = await service.get(principal=_principal(), subscription_id=record.id)
    assert stored.failure_count == 1
    assert stored.last_error == "params_invalid"
    assert stored.last_task_id is None
    assert stored.next_run_at is not None and stored.next_run_at > clock.now()


async def test_two_due_subscriptions_are_both_submitted(clock) -> None:
    service, fake = _service(clock)
    first = await service.create(
        principal=_principal("u1"),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
    )
    second = await service.create(
        principal=_principal("u2"),
        tenant_id="t1",
        workflow_id="US-249",
        cron="* * * * *",
        timezone="UTC",
    )
    clock.set(max(first.next_run_at, second.next_run_at))
    report = await service.trigger_due()
    assert {item["subscription_id"] for item in report["submitted"]} == {
        first.id,
        second.id,
    }
    assert len(fake.calls) == 2


async def test_disabled_subscription_is_not_due(clock) -> None:
    service, fake = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
        enabled=False,
    )
    clock.set(clock.now() + timedelta(hours=1))
    report = await service.trigger_due()
    assert report["submitted"] == [] and fake.calls == []
    stored = await service.get(principal=_principal(), subscription_id=record.id)
    assert stored.next_run_at is None


async def test_manual_trigger_does_not_consume_schedule(clock) -> None:
    service, fake = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-210",
    )
    task_id = await service.trigger(
        principal=_principal(), subscription_id=record.id
    )
    assert task_id == "task-1"
    stored = await service.get(principal=_principal(), subscription_id=record.id)
    assert stored.next_run_at == record.next_run_at
    assert stored.last_task_id == "task-1"
    with pytest.raises(NotFound):
        await service.trigger(
            principal=_principal("u2"), subscription_id=record.id
        )


async def test_memory_store_claim_is_compare_and_swap(clock) -> None:
    store = MemorySubscriptionStore()
    service, _ = _service(clock, store=store)
    record = await service.create(
        principal=_principal(), tenant_id="t1", workflow_id="US-210"
    )
    wrong = await store.claim(
        record.id,
        expected_next_run_at=clock.now(),
        now=clock.now(),
        next_run_at=clock.now() + timedelta(days=1),
    )
    assert wrong is None
    claimed = await store.claim(
        record.id,
        expected_next_run_at=record.next_run_at,
        now=clock.now(),
        next_run_at=record.next_run_at + timedelta(days=7),
    )
    assert claimed is not None and claimed.run_count == 1
    again = await store.claim(
        record.id,
        expected_next_run_at=record.next_run_at,
        now=clock.now(),
        next_run_at=record.next_run_at + timedelta(days=7),
    )
    assert again is None


async def test_delete_and_missing_subscription(clock) -> None:
    service, _ = _service(clock)
    record = await service.create(
        principal=_principal(), tenant_id="t1", workflow_id="US-210"
    )
    deleted = await service.delete(
        principal=_principal(), subscription_id=record.id
    )
    assert deleted.id == record.id
    with pytest.raises(NotFound):
        await service.get(principal=_principal(), subscription_id=record.id)
    with pytest.raises(NotFound):
        await service.delete(principal=_principal(), subscription_id=record.id)


def test_periodic_presets_cover_fourteen_stories() -> None:
    presets = PERIODIC_STORY_PRESETS
    assert len(presets) == 14
    assert len({preset.story_id for preset in presets}) == 14
    assert {preset.cadence for preset in presets} >= {"daily", "weekly", "monthly"}
    for preset in presets:
        assert preset.workflow_id == preset.story_id
        assert preset.task_type in {"doc", "data", "review"}
        assert preset.cron
        assert preset.timezone == "Asia/Shanghai"
        assert preset.title


async def test_presets_are_exposed_and_parse(clock) -> None:
    service, _ = _service(clock)
    exposed = service.periodic_presets()
    assert len(exposed) == 14
    assert exposed[0]["story_id"] == "US-210"
    assert exposed[0]["cron"] == "0 22 * * 0"


async def test_update_covers_each_field_and_rejects_bad_values(clock) -> None:
    service, _ = _service(clock)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-210",
        params={"rules": ["dead_link"], "workflow_id": "US-210"},
    )
    moved = await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={
            "workflow_id": "US-254",
            "timezone": "UTC",
            "task_type": "data",
            "title": "Compliance",
            "params": {"rules": ["term_consistency"]},
        },
    )
    assert moved.workflow_id == "US-254"
    assert moved.timezone == "UTC"
    assert moved.task_type == "data"
    assert moved.title == "Compliance"
    with pytest.raises(ValidationError):
        await service.update(
            principal=_principal(),
            subscription_id=record.id,
            changes={"enabled": "yes"},
        )
    with pytest.raises(ValidationError):
        await service.update(
            principal=_principal(),
            subscription_id=record.id,
            changes={"params": ["not", "a", "mapping"]},
        )
    with pytest.raises(ValidationError):
        await service.update(
            principal=_principal(),
            subscription_id=record.id,
            changes={"title": "  "},
        )
    await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={"params": {"workflow_id": "US-254"}},
    )
    with pytest.raises(ValidationError):
        await service.update(
            principal=_principal(),
            subscription_id=record.id,
            changes={"workflow_id": "US-210"},
        )


async def test_title_only_update_keeps_the_schedule(clock) -> None:
    service, _ = _service(clock)
    record = await service.create(
        principal=_principal(), tenant_id="t1", workflow_id="US-210"
    )
    updated = await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={"title": "Renamed"},
    )
    assert updated.title == "Renamed"
    assert updated.next_run_at == record.next_run_at


async def test_corrupt_schedule_is_recorded_without_crashing(clock) -> None:
    store = MemorySubscriptionStore()
    service, fake = _service(clock, store=store)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
    )
    corrupt = record.with_changes(cron="not a cron", next_run_at=clock.now())
    await store.save(corrupt)
    report = await service.trigger_due()
    assert report["submitted"] == []
    assert report["failed"] == [
        {
            "subscription_id": record.id,
            "error": "cron expression must have exactly five fields",
        }
    ]
    assert fake.calls == []
    stored = await store.get(record.id)
    assert stored is not None and stored.failure_count == 1
    assert stored.enabled is False and stored.next_run_at is None


async def test_submit_without_task_id_is_a_failure(clock) -> None:
    class NoTaskSubmitter:
        async def submit(self, **kwargs: Any):  # noqa: ARG002
            return SimpleNamespace(task=None)

    service = SubscriptionService(
        MemorySubscriptionStore(),
        submit=NoTaskSubmitter().submit,
        clock=clock.now,
        tenant_lookup=_tenant_lookup,
    )
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
    )
    clock.set(record.next_run_at)
    report = await service.trigger_due()
    assert report["failed"] == [
        {
            "subscription_id": record.id,
            "error": "task submitter returned no task id",
        }
    ]


async def test_service_without_tenant_lookup_and_naive_clock(clock) -> None:
    service = SubscriptionService(
        MemorySubscriptionStore(), submit=FakeSubmitter().submit, clock=clock.now
    )
    record = await service.create(
        principal=_principal(), tenant_id="any", workflow_id="US-210"
    )
    assert record.tenant_id == "any"
    naive = SubscriptionService(
        MemorySubscriptionStore(),
        submit=FakeSubmitter().submit,
        clock=lambda: datetime(2026, 1, 1),
    )
    with pytest.raises(ValidationError):
        await naive.create(
            principal=_principal(), tenant_id="t1", workflow_id="US-210"
        )


async def test_platform_admin_sees_all_subscriptions(clock) -> None:
    service, _ = _service(clock)
    first = await service.create(
        principal=_principal("u1"), tenant_id="t1", workflow_id="US-210"
    )
    second = await service.create(
        principal=_principal("u2"), tenant_id="t1", workflow_id="US-246"
    )
    admin = Principal(uid="root", tenant_id="t1", role="platform-admin")
    listed = await service.list_subscriptions(principal=admin)
    assert {item.id for item in listed} == {first.id, second.id}
    assert (await service.get(principal=admin, subscription_id=first.id)).id == first.id


async def test_params_size_and_type_boundaries(clock) -> None:
    service, _ = _service(clock)
    with pytest.raises(ValidationError):
        await service.create(
            principal=_principal(),
            tenant_id="t1",
            workflow_id="custom",
            cron="0 9 * * 1",
            params={"blob": "x" * 70_000},
        )
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="custom",
        cron="0 9 * * 1",
        task_type="doc",
    )
    assert record.task_type == "doc"


async def test_scheduler_run_once_start_and_stop(clock) -> None:
    service, _ = _service(clock)
    scheduler = SubscriptionScheduler(service, interval_s=0.01)
    assert await scheduler.run_once() == {
        "checked": 0,
        "submitted": [],
        "failed": [],
    }
    scheduler.start()
    await asyncio.sleep(0.03)
    await scheduler.stop()
    with pytest.raises(ValueError):
        SubscriptionScheduler(service, interval_s=0)


async def test_scheduler_survives_service_errors(clock) -> None:
    class BrokenService:
        async def trigger_due(self):
            raise RuntimeError("boom")

    scheduler = SubscriptionScheduler(BrokenService(), interval_s=0.01)
    scheduler.start()
    await asyncio.sleep(0.03)
    await scheduler.stop()


async def test_audit_failure_does_not_block_trigger(clock) -> None:
    class ToggleAudit:
        def __init__(self) -> None:
            self.fail = False

        async def append(self, **kwargs: Any):  # noqa: ARG002
            if self.fail:
                raise RuntimeError("audit down")

    audit = ToggleAudit()
    fake = FakeSubmitter()
    service = SubscriptionService(
        MemorySubscriptionStore(),
        submit=fake.submit,
        clock=clock.now,
        tenant_lookup=_tenant_lookup,
        audit=audit,
    )
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-247",
        cron="* * * * *",
        timezone="UTC",
    )
    audit.fail = True
    clock.set(record.next_run_at)
    report = await service.trigger_due()
    assert report["submitted"][0]["task_id"] == "task-1"


async def test_update_persists_immutable_copies(clock) -> None:
    store = MemorySubscriptionStore()
    service, _ = _service(clock, store=store)
    record = await service.create(
        principal=_principal(),
        tenant_id="t1",
        workflow_id="US-210",
        params={"rules": ["dead_link"]},
    )
    original_params = dict(record.params)
    updated = await service.update(
        principal=_principal(),
        subscription_id=record.id,
        changes={"params": {"rules": ["anchor"]}},
    )
    assert record.params == original_params
    assert updated.params == {"rules": ["anchor"]}
    fetched = await store.get(record.id)
    assert fetched is not None and fetched.params == {"rules": ["anchor"]}
    assert fetched is not updated
    changed = replace(fetched, title="external")
    assert changed.title == "external" and fetched.title != "external"