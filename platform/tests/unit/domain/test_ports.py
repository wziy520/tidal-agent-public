from __future__ import annotations

import inspect

from tidal.calendar import TidalCalendar
from tidal.fairshare import drf_allocate, edf_sort
from tidal.headroom import Hysteresis, compute_headroom, normalize_margin
from tidal.ports import (
    AuditRepo,
    CheckpointStore,
    EventSink,
    JobLauncher,
    MetricsSource,
    QueueRepo,
    TaskRepo,
    TenantRepo,
    UsageRepo,
)

CONTRACT_METHODS = {
    TaskRepo: ["get", "save", "by_idempotency", "list", "count_running"],
    QueueRepo: ["enqueue", "dequeue_batch", "position", "requeue", "depth"],
    TenantRepo: ["get", "save", "list", "by_owner"],
    AuditRepo: ["append", "query"],
    UsageRepo: ["record", "daily_totals"],
    EventSink: ["publish"],
    CheckpointStore: ["put", "get"],
    JobLauncher: ["launch", "cancel", "signal_drain"],
    MetricsSource: ["query_signals"],
}


def test_protocols__expose_contract_methods():
    for protocol, methods in CONTRACT_METHODS.items():
        for method in methods:
            assert callable(getattr(protocol, method, None)), (protocol, method)


def test_signature__task_repo_methods():
    assert list(inspect.signature(TaskRepo.get).parameters) == ["self", "task_id"]
    assert list(inspect.signature(TaskRepo.save).parameters) == ["self", "task"]
    assert list(inspect.signature(TaskRepo.by_idempotency).parameters) == [
        "self",
        "tenant_id",
        "key",
    ]
    assert list(inspect.signature(TaskRepo.list).parameters) == [
        "self",
        "tenant_id",
        "state",
        "page",
        "limit",
    ]
    assert list(inspect.signature(TaskRepo.count_running).parameters) == [
        "self",
        "tenant_id",
    ]


def test_signature__queue_repo_methods():
    assert list(inspect.signature(QueueRepo.dequeue_batch).parameters) == [
        "self",
        "limit",
        "exclude_tenants",
    ]
    assert list(inspect.signature(QueueRepo.position).parameters) == ["self", "task_id"]
    assert list(inspect.signature(QueueRepo.requeue).parameters) == ["self", "entry"]
    assert list(inspect.signature(QueueRepo.depth).parameters) == ["self"]


def test_signature__drf_allocate__positional_and_keyword_only():
    params = inspect.signature(drf_allocate).parameters
    assert list(params)[:4] == ["candidates", "usage", "weights", "capacity_slots"]
    assert params["alpha"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["t_ref_s"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["alpha"].default == 0.2


def test_signature__edf_sort__single_list():
    assert list(inspect.signature(edf_sort).parameters) == ["entries"]


def test_signature__headroom_contract():
    assert list(inspect.signature(normalize_margin).parameters) == [
        "value",
        "redline",
        "direction",
    ]
    params = inspect.signature(compute_headroom).parameters
    assert list(params)[:2] == ["signals", "redlines"]
    assert params["directions"].kind is inspect.Parameter.KEYWORD_ONLY
    assert list(inspect.signature(Hysteresis.update).parameters) == [
        "self",
        "headroom",
        "window_open",
    ]


def test_signature__calendar_constructor():
    assert list(inspect.signature(TidalCalendar.__init__).parameters) == [
        "self",
        "tz",
        "weekday_windows",
        "weekend_all_day",
        "holidays",
        "workday_overrides",
        "override",
        "drain_lead",
    ]


def test_signature__task_transition__actor_keyword_only():
    from tidal.models import Task

    params = inspect.signature(Task.transition).parameters
    assert list(params)[:4] == ["self", "to", "now", "reason"]
    assert params["actor"].kind is inspect.Parameter.KEYWORD_ONLY
    assert params["actor"].default == "system"


def test_signature__checkpoint_and_launcher():
    assert list(inspect.signature(CheckpointStore.put).parameters) == [
        "self",
        "task_id",
        "step",
        "blob",
    ]
    assert list(inspect.signature(JobLauncher.launch).parameters) == [
        "self",
        "task",
        "tenant",
    ]