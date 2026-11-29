"""Tiny health/metrics HTTP server for the sandbox Pod (port 8080)."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HEALTHZ = "/healthz"
READYZ = "/readyz"
METRICS = "/metrics"
JSON_TYPE = "application/json"
TEXT_TYPE = "text/plain; version=0.0.4"


@dataclass
class HealthState:
    ready: bool = False


def render_path(
    path: str, state: HealthState, metrics_fn: Callable[[], str]
) -> tuple[int, str, str]:
    if path == HEALTHZ:
        return 200, JSON_TYPE, '{"status":"ok"}'
    if path == READYZ:
        status = 200 if state.ready else 503
        body = '{"status":"ok"}' if state.ready else '{"status":"not_ready"}'
        return status, JSON_TYPE, body
    if path == METRICS:
        return 200, TEXT_TYPE, metrics_fn()
    return 404, JSON_TYPE, '{"error":"not_found"}'


class HealthServer:
    def __init__(
        self,
        state: HealthState,
        metrics_fn: Callable[[], str],
        port: int,
        *,
        host: str = "0.0.0.0",
    ) -> None:
        self._state = state
        self._metrics_fn = metrics_fn
        self._host = host
        self._port = port
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._port <= 0 or self._server is not None:
            return
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - http.server API
                status, content_type, body = render_path(
                    self.path, outer._state, outer._metrics_fn
                )
                payload = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args: object) -> None:
                return

        self._server = ThreadingHTTPServer((self._host, self._port), _Handler)
        self._thread = threading.Thread(
            target=self._server.serve_forever, daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=2)
            self._thread = None