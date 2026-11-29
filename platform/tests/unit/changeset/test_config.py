"""Distributor settings: spec env names for multi-repo plans."""

from __future__ import annotations

import pytest
from pydantic import ValidationError as PydanticValidationError

from services.distributor.config import DistributorSettings


def test_plan_env_names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TIDAL_DISTRIBUTOR_MAX_TARGETS", "123")
    monkeypatch.setenv("TIDAL_DISTRIBUTOR_PREVIEW_TTL_S", "42")
    monkeypatch.setenv("TIDAL_DISTRIBUTOR_RATE_LIMIT_PER_HOST", "7")
    monkeypatch.setenv("TIDAL_DISTRIBUTOR_SINGLE_MAX_TARGETS", "5")
    settings = DistributorSettings()
    assert settings.max_plan_targets == 123
    assert settings.preview_ttl_s == 42
    assert settings.rate_limit_per_host == 7
    assert settings.max_targets == 5


def test_plan_targets_are_bounded() -> None:
    with pytest.raises(PydanticValidationError):
        DistributorSettings(max_plan_targets=0)
    with pytest.raises(PydanticValidationError):
        DistributorSettings(max_plan_targets=501)
    with pytest.raises(PydanticValidationError):
        DistributorSettings(single_max_targets=51)


def test_legacy_alias_is_read_only_property() -> None:
    settings = DistributorSettings(single_max_targets=7)
    assert settings.max_targets == 7