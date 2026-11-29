"""Row <-> domain conversions shared by PG repositories."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from tidal.errors import ValidationError
from tidal.models import (
    AuditEntry,
    QueueEntry,
    Task,
    TaskType,
    Tenant,
    TenantQuota,
)
from tidal.org import DataLevel
from tidal.statemachine import TaskState

TASK_FIELDS = (
    "id",
    "tenant_id",
    "owner_uid",
    "task_type",
    "title",
    "params",
    "priority",
    "deadline",
    "idempotency_key",
    "state",
    "attempts",
    "max_attempts",
    "checkpoint_uri",
    "checkpoint_step",
    "result_uri",
    "error",
    "est_cpu",
    "est_mem_gb",
    "est_duration_s",
    "tokens_used",
    "cpu_seconds",
    "created_at",
    "updated_at",
    "queued_at",
    "started_at",
    "finished_at",
    # Spec 10 §8 ABAC/治理：必须完整往返，否则配额/调度/egress 会降级。
    "org_unit_id",
    "project_id",
    "data_level",
    "zone",
    # Spec 13 clearance floor + reviewer separation and batch lineage.
    "clearance",
    "reviewer_uid",
    "batch_id",
    "batch_index",
    "batch_size",
    "parent_task_id",
    # Spec 15 review workbench decision state.
    "review_state",
    "adopted_at",
)

TENANT_FIELDS = (
    "id",
    "owner_uid",
    "display_name",
    "kind",
    "namespace",
    "max_concurrent",
    "daily_cpu_hours",
    "daily_tokens",
    "weight",
    "storage_gb",
    "mcp_calls_per_day",
    "egress_gb",
    "org_unit_id",
    "bu",
    "data_domain",
    "sovereignty_profile",
    "created_at",
)


def validate_page(page: int, limit: int) -> None:
    if page < 1:
        raise ValidationError("page must be >= 1")
    if limit < 1:
        raise ValidationError("limit must be >= 1")


def task_to_values(task: Task) -> dict[str, Any]:
    values = {name: getattr(task, name) for name in TASK_FIELDS}
    values["task_type"] = task.task_type.value
    values["state"] = task.state.value
    values["data_level"] = task.data_level.value
    return values


def task_from_mapping(mapping: Mapping[str, Any]) -> Task:
    data = {name: mapping[name] for name in TASK_FIELDS}
    data["task_type"] = TaskType(data["task_type"])
    data["state"] = TaskState(data["state"])
    data["data_level"] = DataLevel(data.get("data_level") or DataLevel.L2.value)
    return Task(**data)


def queue_entry_from_mapping(mapping: Mapping[str, Any]) -> QueueEntry:
    return QueueEntry(
        task_id=mapping["task_id"],
        tenant_id=mapping["tenant_id"],
        priority=mapping["priority"],
        deadline=mapping["deadline"],
        enqueue_seq=mapping["enqueue_seq"],
        queued_at=mapping["queued_at"],
        est_cpu=mapping["est_cpu"],
        est_mem_gb=mapping["est_mem_gb"],
        run_after=mapping.get("run_after"),
    )


def tenant_to_values(tenant: Tenant) -> dict[str, Any]:
    return {
        "id": tenant.id,
        "owner_uid": tenant.owner_uid,
        "display_name": tenant.display_name,
        "kind": tenant.kind,
        "namespace": tenant.namespace,
        "max_concurrent": tenant.quota.max_concurrent,
        "daily_cpu_hours": tenant.quota.daily_cpu_hours,
        "daily_tokens": tenant.quota.daily_tokens,
        "weight": tenant.quota.weight,
        "storage_gb": tenant.quota.storage_gb,
        "mcp_calls_per_day": tenant.quota.mcp_calls_per_day,
        "egress_gb": tenant.quota.egress_gb,
        "org_unit_id": tenant.org_unit_id,
        "bu": tenant.bu,
        "data_domain": tenant.data_domain,
        "sovereignty_profile": tenant.sovereignty_profile,
        "created_at": tenant.created_at,
    }


def tenant_from_mapping(mapping: Mapping[str, Any]) -> Tenant:
    return Tenant(
        id=mapping["id"],
        owner_uid=mapping["owner_uid"],
        display_name=mapping["display_name"],
        kind=mapping["kind"],
        namespace=mapping["namespace"],
        quota=TenantQuota(
            max_concurrent=mapping["max_concurrent"],
            daily_cpu_hours=mapping["daily_cpu_hours"],
            daily_tokens=mapping["daily_tokens"],
            weight=mapping["weight"],
            storage_gb=mapping.get("storage_gb") or 0.0,
            mcp_calls_per_day=mapping.get("mcp_calls_per_day") or 0,
            egress_gb=mapping.get("egress_gb") or 0.0,
        ),
        org_unit_id=mapping.get("org_unit_id"),
        bu=mapping.get("bu"),
        data_domain=mapping.get("data_domain"),
        sovereignty_profile=mapping.get("sovereignty_profile"),
        created_at=mapping["created_at"],
    )


def audit_to_values(entry: AuditEntry) -> dict[str, Any]:
    return {
        "entry_id": entry.entry_id,
        "tenant_id": entry.tenant_id,
        "actor": entry.actor,
        "action": entry.action,
        "target": entry.target,
        "payload": entry.payload,
        "ts": entry.ts,
        "prev_hash": entry.prev_hash,
        "hash": entry.hash,
    }


def audit_from_mapping(mapping: Mapping[str, Any]) -> AuditEntry:
    return AuditEntry(
        entry_id=mapping["entry_id"],
        tenant_id=mapping["tenant_id"],
        actor=mapping["actor"],
        action=mapping["action"],
        target=mapping["target"],
        payload=mapping["payload"],
        ts=mapping["ts"],
        prev_hash=mapping["prev_hash"],
        hash=mapping["hash"],
    )