"""Entrypoint for the TidalAgent egress gateway (port 8006).

Startup is fail-fast: invalid sovereignty profiles or missing audit sinks abort
construction.  The actual decision engine lives in ``policy.py``; this module
only wires configuration and uvicorn.
"""

from __future__ import annotations

from services.egressgateway.routes import create_app

__all__ = ["app", "create_app"]

app = create_app()


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8006)  # noqa: S104 - cluster-internal