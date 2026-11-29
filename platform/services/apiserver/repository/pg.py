"""Production repository bundle factory.

The PG adapters for tasks/queue/tenants/audit/usage live in ``tidal.adapters.pg``.
Template, outbox, idempotency-fingerprint and tenant-status storage are
access-layer extensions; until their SQL adapters land (tracked as a Wave-2
follow-up), production deployments must inject a prepared :class:`RepoBundle`
into :func:`services.apiserver.app.create_app`.

This module intentionally does not fabricate a DSN/Redis connection at import
time; the composition root owns connection lifecycle.
"""

from __future__ import annotations

from services.apiserver.repository.protocols import RepoBundle


def build_pg_bundle(_settings: object) -> RepoBundle:
    """Fail fast: the production bundle must be wired by the deploy root."""

    raise RuntimeError(
        "PG repository bundle is not wired yet; inject RepoBundle into create_app"
    )