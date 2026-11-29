"""Iteration 9: the subscription ticker is enabled by Helm configuration."""

from __future__ import annotations

from services.apiserver.app import _subscription_tick_seconds


def test_tick_is_disabled_without_configuration(monkeypatch) -> None:
    monkeypatch.delenv("TIDAL_SUBSCRIPTION_TICK_S", raising=False)
    assert _subscription_tick_seconds() == 0.0


def test_tick_parses_positive_interval(monkeypatch) -> None:
    monkeypatch.setenv("TIDAL_SUBSCRIPTION_TICK_S", "30")
    assert _subscription_tick_seconds() == 30.0


def test_tick_rejects_garbage_and_negative_values(monkeypatch) -> None:
    monkeypatch.setenv("TIDAL_SUBSCRIPTION_TICK_S", "soon")
    assert _subscription_tick_seconds() == 0.0
    monkeypatch.setenv("TIDAL_SUBSCRIPTION_TICK_S", "-5")
    assert _subscription_tick_seconds() == 0.0