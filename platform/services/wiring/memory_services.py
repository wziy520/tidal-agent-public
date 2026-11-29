"""Credential vault, distributor and notifier assembly for the memory stack.

The composition root keeps the memory adapters for infrastructure while the
distributor and notifier business services stay real.  One shared distribution
store and one shared preference store are used by both the API server and the
control-plane services, so API reads observe what the distributor wrote and
per-uid preferences apply to every channel.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from services.apiserver.settings import APISettings
from services.distributor.executor import DistributionExecutor
from services.distributor.filesync import FileSyncExecutor, MemoryFileStore
from services.distributor.gitproxy import GitPushProxy
from services.distributor.planner import DistributionPlanner
from services.distributor.service import DistributorService
from services.distributor.store import MemoryDistributionStore
from services.distributor.webhook import WebhookSender
from services.notifier.channels import InAppChannel, MemoryInAppStore
from services.notifier.deadletter import MemoryDeadLetterQueue
from services.notifier.dispatcher import NotificationDispatcher
from services.notifier.preferences import MemoryPreferenceStore
from services.notifier.service import NotifierService
from services.wiring.fake_services import (
    ArtifactResultSource,
    FakeGitHost,
    RecordingChannel,
)
from tidal.adapters.vault import (
    HostPolicy,
    LocalKMS,
    MemoryCredentialStore,
    Vault,
    window_from_task,
)
from tidal.distribution import DistributionRecord
from tidal.models import Task
from tidal.statemachine import TaskState

logger = logging.getLogger(__name__)

VAULT_MASTER_KEY = b"\x42" * 32
TERMINAL_EVENTS = {
    TaskState.SUCCEEDED: "task.succeeded",
    TaskState.FAILED: "task.failed",
}


class SharedDistributionStore:
    """One distributor store exposed under both service and API protocols."""

    def __init__(self, inner: MemoryDistributionStore) -> None:
        self._inner = inner

    async def get(self, record_id: str) -> DistributionRecord | None:
        return await self._inner.get(record_id)

    async def save(self, record: DistributionRecord) -> None:
        await self._inner.save(record)

    async def list_by_task(self, task_id: str) -> list[DistributionRecord]:
        return await self._inner.list_by_task(task_id)

    async def list_for_task(self, task_id: str) -> list[DistributionRecord]:
        return await self._inner.list_by_task(task_id)


class TerminalFanout:
    """Runner terminal hook: notify the owner, then run result distribution."""

    def __init__(self, notifier: NotifierService, distributor: DistributorService):
        self._notifier = notifier
        self._distributor = distributor

    async def handle(self, task: Task) -> None:
        await self._notify(task)
        try:
            await self._distributor.distribute(task.id)
        except Exception:  # noqa: BLE001 - delivery must not break reconciliation
            logger.exception(
                "terminal distribution failed", extra={"task_id": task.id}
            )

    async def _notify(self, task: Task) -> None:
        event = TERMINAL_EVENTS.get(task.state)
        if event is None:
            return
        try:
            await self._notifier.notify_task_event(task, event)
        except Exception:  # noqa: BLE001 - notifications never block the runner
            logger.warning(
                "terminal notification failed", extra={"task_id": task.id}
            )


@dataclass(frozen=True)
class MemoryServices:
    vault: Vault
    credentials: MemoryCredentialStore
    distribution_store: MemoryDistributionStore
    api_distributions: SharedDistributionStore
    distributor: DistributorService
    notifier: NotifierService
    notification_prefs: MemoryPreferenceStore
    inapp: MemoryInAppStore
    deadletter: MemoryDeadLetterQueue
    channels: dict[str, Any]
    git: FakeGitHost
    files: MemoryFileStore
    fanout: TerminalFanout


def _window_lookup(
    tasks: Any, grace_s: int
) -> Callable[[str], Awaitable[Any]]:
    async def lookup(task_id: str) -> Any:
        task = await tasks.get(task_id)
        return None if task is None else window_from_task(task, grace_s=grace_s)

    return lookup


def _build_vault(
    settings: APISettings, clock: Any, stores: Any
) -> tuple[Vault, MemoryCredentialStore]:
    credential_store = MemoryCredentialStore()
    policy = HostPolicy(
        entries=tuple(settings.credential_allowed_hosts),
        per_owner={
            owner: tuple(hosts)
            for owner, hosts in settings.credential_owner_hosts.items()
        },
        require=settings.credential_require_allowlist,
    )
    vault = Vault(
        LocalKMS(VAULT_MASTER_KEY),
        store=credential_store,
        audit=stores.audit,
        clock=clock.now,
        host_policy=policy,
        platform_admins=frozenset(settings.vault_platform_admins),
        task_window_lookup=_window_lookup(
            stores.task_repo, settings.distribution_grace_s
        ),
        max_ttl_s=settings.credential_max_ttl_s,
        max_secret_bytes=settings.credential_max_secret_bytes,
    )
    return vault, credential_store


def _build_notifier(
    clock: Any, preferences: MemoryPreferenceStore
) -> tuple[NotifierService, MemoryInAppStore, MemoryDeadLetterQueue, dict[str, Any]]:
    inapp = MemoryInAppStore()
    channels: dict[str, Any] = {
        "inapp": InAppChannel(inapp, clock=clock.now),
        "im": RecordingChannel("im"),
        "email": RecordingChannel("email"),
    }
    deadletter = MemoryDeadLetterQueue()
    dispatcher = NotificationDispatcher(
        preferences,
        channels,
        deadletter,
        max_attempts=1,
        retry_backoff_s=0.0,
        clock=clock.now,
    )
    return NotifierService(dispatcher, preferences), inapp, deadletter, channels


def _build_distributor(
    settings: APISettings,
    clock: Any,
    stores: Any,
    vault: Vault,
    notifier: NotifierService,
) -> tuple[DistributorService, MemoryDistributionStore, FakeGitHost, MemoryFileStore]:
    store = MemoryDistributionStore()
    git = FakeGitHost()
    results = ArtifactResultSource(stores.artifacts)
    files = MemoryFileStore()
    planner = DistributionPlanner(
        store,
        vault,
        audit=stores.audit,
        clock=clock.now,
        max_targets=settings.distribution_max_targets,
    )
    executor = DistributionExecutor(
        store=store,
        tasks=stores.task_repo,
        vault=vault,
        planner=planner,
        git=GitPushProxy(git, results),
        files=FileSyncExecutor(files, results),
        webhooks=WebhookSender(allow_http=True, require_allowlist=False),
        audit=stores.audit,
        notifier=notifier,
        clock=clock.now,
    )
    service = DistributorService(planner, executor, stores.task_repo, store)
    return service, store, git, files


def build_memory_services(
    settings: APISettings, clock: Any, stores: Any
) -> MemoryServices:
    preferences = MemoryPreferenceStore()
    notifier, inapp, deadletter, channels = _build_notifier(clock, preferences)
    vault, credentials = _build_vault(settings, clock, stores)
    distributor, store, git, files = _build_distributor(
        settings, clock, stores, vault, notifier
    )
    return MemoryServices(
        vault=vault,
        credentials=credentials,
        distribution_store=store,
        api_distributions=SharedDistributionStore(store),
        distributor=distributor,
        notifier=notifier,
        notification_prefs=preferences,
        inapp=inapp,
        deadletter=deadletter,
        channels=channels,
        git=git,
        files=files,
        fanout=TerminalFanout(notifier, distributor),
    )