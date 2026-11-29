"""Distribution planning from immutable task params and owner credentials."""

from __future__ import annotations

import fnmatch
import hashlib
import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from services.distributor.store import DistributionStore
from tidal.adapters.vault_crypto import append_audit
from tidal.distribution import (
    MAX_DISTRIBUTION_TARGETS,
    Credential,
    CredentialPurpose,
    DistributionRecord,
    DistributionTarget,
    distribution_targets_from_params,
)
from tidal.errors import ValidationError
from tidal.models import Task, require_aware
from tidal.ports import AuditRepo, CredentialVault

_PURPOSE_FOR_KIND = {
    "git_push": CredentialPurpose.GIT_PUSH,
    "file_sync": CredentialPurpose.FILE_SYNC,
    "webhook": CredentialPurpose.WEBHOOK,
}


def branch_in_scope(branch: str, scope: Mapping[str, Any]) -> bool:
    single = scope.get("branch")
    if isinstance(single, str):
        return branch == single or fnmatch.fnmatchcase(branch, single)
    patterns = scope.get("branches")
    if isinstance(patterns, (list, tuple)):
        return any(
            isinstance(pattern, str) and fnmatch.fnmatchcase(branch, pattern)
            for pattern in patterns
        )
    return False


def path_within(child: str, parent: str) -> bool:
    child_segments = tuple(child.split("/"))
    parent_segments = tuple(parent.split("/"))
    return (
        len(child_segments) >= len(parent_segments)
        and child_segments[: len(parent_segments)] == parent_segments
    )


def find_credential(
    credentials: list[Credential],
    purpose: CredentialPurpose,
    host: str | None,
    now: datetime,
) -> Credential | None:
    for credential in credentials:
        if credential.purpose != purpose or credential.status != "active":
            continue
        if credential.expires_at is not None and credential.expires_at <= now:
            continue
        if host is not None and credential.host != host:
            continue
        return credential
    return None


def distribution_id(task_id: str, index: int, target: DistributionTarget) -> str:
    canonical = json.dumps(
        target.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    material = f"{task_id}|{index}|{canonical}".encode()
    return hashlib.sha256(material).hexdigest()[:32]


class DistributionPlanner:
    def __init__(
        self,
        store: DistributionStore,
        vault: CredentialVault,
        *,
        audit: AuditRepo | None = None,
        clock: Callable[[], datetime] | None = None,
        max_targets: int = MAX_DISTRIBUTION_TARGETS,
    ) -> None:
        self._store = store
        self._vault = vault
        self._audit = audit
        self._clock = clock or (lambda: datetime.now(UTC))
        self._max_targets = max_targets

    def _now(self) -> datetime:
        return require_aware(self._clock())

    async def plan(self, task: Task) -> list[DistributionRecord]:
        existing = await self._store.list_by_task(task.id)
        if existing:
            return existing
        targets = distribution_targets_from_params(task.params)
        if not targets:
            return []
        if len(targets) > self._max_targets:
            raise ValidationError("too many distribution targets")
        now = self._now()
        credentials = await self._vault.list(task.owner_uid)
        for index, target in enumerate(targets):
            self._check_target(index, target, credentials, now)
        records = [
            DistributionRecord(
                id=distribution_id(task.id, index, target),
                task_id=task.id,
                owner_uid=task.owner_uid,
                target=target,
                created_at=now,
                updated_at=now,
            )
            for index, target in enumerate(targets)
        ]
        await append_audit(
            self._audit,
            "distribution.planned",
            task.owner_uid,
            {"task_id": task.id, "owner_uid": task.owner_uid, "count": len(records)},
            now=now,
        )
        for record in records:
            await self._store.save(record)
        return records

    def _check_target(
        self,
        index: int,
        target: DistributionTarget,
        credentials: list[Credential],
        now: datetime,
    ) -> None:
        if target.kind == "console":
            return
        purpose = _PURPOSE_FOR_KIND[target.kind]
        host: str | None = target.host
        if target.kind == "webhook":
            host = (urlsplit(target.webhook_url or "").hostname or "").lower()
        credential = find_credential(credentials, purpose, host, now)
        if credential is None:
            raise ValidationError(f"target {index} has no registered credential")
        if target.kind == "git_push":
            if target.repo != credential.scope.get("repo") or not branch_in_scope(
                target.branch or "", credential.scope
            ):
                raise ValidationError(f"target {index} is outside the git credential scope")
        elif target.kind == "file_sync":
            prefix = credential.scope.get("path_prefix")
            # A missing scope key is not an allow-all: historical/migrated
            # credentials must be re-registered before they can sync files.
            if not isinstance(prefix, str) or not prefix:
                raise ValidationError(
                    f"target {index} credential has no file scope"
                )
            if not path_within(target.path_prefix or "", prefix):
                raise ValidationError(f"target {index} is outside the file credential scope")
        elif target.kind == "webhook":
            prefix = credential.scope.get("path_prefix")
            path = urlsplit(target.webhook_url or "").path
            if not isinstance(prefix, str) or not prefix:
                raise ValidationError(
                    f"target {index} credential has no webhook scope"
                )
            # Segment boundary: "/hooks" must not allow "/hooks-evil".
            normalized = prefix.rstrip("/") or "/"
            if not (path == normalized or path.startswith(normalized + "/")):
                raise ValidationError(f"target {index} is outside the webhook scope")