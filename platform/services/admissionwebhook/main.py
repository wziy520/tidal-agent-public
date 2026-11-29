"""Process entrypoint: ``python -m services.admissionwebhook.main``.

The webhook is served over TLS on 8443 (the apiserver requires HTTPS with a
CA bundle it trusts).  ``--check`` validates configuration/readiness without
binding the port and is used by the container startup probe in CI.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

import uvicorn

from services.admissionwebhook.app import create_app
from services.admissionwebhook.config import AdmissionWebhookSettings
from services.admissionwebhook.metrics import AdmissionMetrics
from services.admissionwebhook.service import AdmissionService

logger = logging.getLogger(__name__)


def build_service(
    settings: AdmissionWebhookSettings, metrics: AdmissionMetrics | None = None
) -> AdmissionService:
    metrics = metrics or AdmissionMetrics()
    return AdmissionService(
        policy=settings.policy(),
        scan_source=settings.build_scan_source(),
        signature_verifier=settings.build_signature_verifier(),
        metrics=metrics,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tidal-admission-webhook")
    parser.add_argument(
        "--check", action="store_true", help="validate configuration and exit"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO)
    try:
        settings = AdmissionWebhookSettings.from_env()
        service = build_service(settings)
    except ValueError as exc:
        logger.error("invalid admission webhook configuration: %s", exc)
        return 2
    state = service.ready()
    if args.check:
        print(json.dumps(state, ensure_ascii=False, sort_keys=True))
        return 0 if state["ready"] else 1
    if not state["ready"]:
        logger.error("admission webhook is not ready: %s", state["checks"])
        return 1
    app = create_app(service, service.metrics)
    if not settings.tls_cert_file:
        logger.warning(
            "serving admission webhook without TLS; only acceptable behind a TLS-terminating proxy"
        )
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        ssl_certfile=settings.tls_cert_file or None,
        ssl_keyfile=settings.tls_key_file or None,
        log_level="info",
        access_log=False,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - process entrypoint
    sys.exit(main())