"""Notifier-specific errors."""

from __future__ import annotations

from tidal.errors import TidalError


class ServiceUnavailable(TidalError):
    """The notifier service token (or another mandatory dependency) is absent."""

    code = "service_unavailable"
    http_status = 503