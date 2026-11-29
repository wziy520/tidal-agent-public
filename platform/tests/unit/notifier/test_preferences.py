"""Preference storage and default routing."""

from __future__ import annotations

import pytest

from services.notifier.preferences import MemoryPreferenceStore
from tidal.distribution import NotificationPreference


@pytest.mark.asyncio
async def test_preference_store_is_uid_scoped():
    store = MemoryPreferenceStore()
    a = NotificationPreference(uid="u-1", channels=["inapp"], events=["task.*"])
    b = NotificationPreference(
        uid="u-2",
        channels=["im"],
        im_webhook="https://hooks.example.com/im",
        events=[],
    )
    await store.save(a)
    await store.save(b)
    assert await store.get("u-1") == a
    assert await store.get("u-2") == b
    assert await store.get("u-3") is None


@pytest.mark.asyncio
async def test_preference_store_upserts():
    store = MemoryPreferenceStore()
    await store.save(NotificationPreference(uid="u-1", channels=["inapp"]))
    await store.save(
        NotificationPreference(uid="u-1", channels=["inapp"], events=["distribution.*"])
    )
    stored = await store.get("u-1")
    assert stored is not None and stored.events == ["distribution.*"]