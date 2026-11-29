"""Distributor-specific errors."""

from __future__ import annotations

from tidal.errors import TidalError


class ServiceUnavailable(TidalError):
    """The service token (or another mandatory dependency) is not configured."""

    code = "service_unavailable"
    http_status = 503