"""Real Alertmanager webhook delivery (rule -> evaluator -> Alertmanager -> sink).

Opt-in and runnable in two modes:

Native binaries (fastest, no Docker daemon):
    TIDAL_TEST_ALERTING=1 \
    TIDAL_AM_BIN=/tmp/tidal-obs/alertmanager/alertmanager \
    TIDAL_PROM_BIN=/tmp/tidal-obs/prometheus/prometheus \
    pytest deploy/tests/test_alert_delivery.py -q

Docker (Prometheus evaluates the rule):
    TIDAL_TEST_ALERTING=1 pytest deploy/tests/test_alert_delivery.py -q

The same file doubles as a promtool/amtool config gate: set
``TIDAL_PROMTOOL_BIN`` / ``TIDAL_AMTOOL_BIN`` to validate natively, otherwise
the containers are used when Docker is available.
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Self

import pytest
import yaml
from conftest import REPO_ROOT

PROM_DIR = REPO_ROOT / "deploy" / "prometheus"
RULE_DIR = PROM_DIR / "rules"
PROM_IMAGE = os.environ.get("TIDAL_PROM_IMAGE", "prom/prometheus:v2.53.2")
AM_IMAGE = os.environ.get("TIDAL_AM_IMAGE", "prom/alertmanager:v0.27.0")
DOCKER = shutil.which("docker")
AM_BIN = os.environ.get("TIDAL_AM_BIN")
PROM_BIN = os.environ.get("TIDAL_PROM_BIN")
PROMTOOL_BIN = os.environ.get("TIDAL_PROMTOOL_BIN")
AMTOOL_BIN = os.environ.get("TIDAL_AMTOOL_BIN")

pytestmark = pytest.mark.skipif(
    os.environ.get("TIDAL_TEST_ALERTING") != "1",
    reason="set TIDAL_TEST_ALERTING=1 to run real delivery/validation tests",
)


def _native_mode() -> bool:
    return bool(AM_BIN and PROM_BIN)


def _docker(*args: str, timeout: float = 180, check: bool = True) -> subprocess.CompletedProcess[str]:
    if DOCKER is None:
        raise AssertionError("docker CLI not installed")
    result = subprocess.run(
        [DOCKER, *args], capture_output=True, text=True, timeout=timeout, check=False
    )
    if check and result.returncode != 0:
        raise AssertionError(f"docker {' '.join(args)} failed:\n{result.stderr}")
    return result


def _ensure_image(image: str) -> None:
    if _docker("image", "inspect", image, check=False).returncode == 0:
        return
    _docker("pull", image, timeout=600)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_http(url: str, timeout: float = 90) -> None:
    # Bypass HTTP(S)_PROXY: localhost probes must not hit the corporate proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(url, timeout=2) as response:
                if response.status == 200:
                    return
        except Exception:  # noqa: BLE001 - retry until deadline
            time.sleep(0.5)
    raise AssertionError(f"endpoint did not become ready: {url}")


class _Receiver:
    def __init__(self) -> None:
        self.payloads: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("content-length", "0"))
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    payload = {"raw": raw.decode("utf-8", errors="replace")}
                with receiver._lock:
                    receiver.payloads.append(payload)
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *_args: Any) -> None:
                return None

        self.port = _free_port()
        self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def wait_for_alert(self, name: str, timeout: float = 120) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                for payload in self.payloads:
                    for alert in payload.get("alerts", []):
                        if alert.get("labels", {}).get("alertname") == name:
                            return payload
            time.sleep(0.5)
        raise AssertionError(f"alert {name} not delivered; payloads={self.payloads!r}")


def _write_alertmanager_config(tmp_path: Path, webhook_url: str) -> Path:
    document = {
        "route": {
            "receiver": "webhook",
            "group_by": ["alertname"],
            "group_wait": "1s",
            "group_interval": "1s",
            "repeat_interval": "1h",
        },
        "receivers": [
            {
                "name": "webhook",
                "webhook_configs": [
                    {"url": webhook_url, "send_resolved": False}
                ],
            }
        ],
    }
    path = tmp_path / "alertmanager.yml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _write_rules(tmp_path: Path) -> Path:
    document = {
        "groups": [
            {
                "name": "delivery-smoke",
                "interval": "1s",
                "rules": [
                    {
                        "alert": "TidalAlertDeliverySmoke",
                        "expr": "vector(1)",
                        "labels": {"severity": "P1", "service": "delivery-test"},
                        "annotations": {"summary": "alert delivery smoke"},
                    }
                ],
            }
        ]
    }
    path = tmp_path / "rules.yml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _write_prometheus_config(
    tmp_path: Path,
    alertmanager_port: int,
    rule_path: str,
    alertmanager_host: str = "127.0.0.1",
) -> Path:
    document = {
        "global": {"scrape_interval": "1s", "evaluation_interval": "1s"},
        "rule_files": [rule_path],
        "alerting": {
            "alertmanagers": [
                {
                    "static_configs": [
                        {"targets": [f"{alertmanager_host}:{alertmanager_port}"]}
                    ]
                }
            ]
        },
    }
    path = tmp_path / "prometheus.yml"
    path.write_text(yaml.safe_dump(document, sort_keys=False), encoding="utf-8")
    return path


def _local_env() -> dict[str, str]:
    env = dict(os.environ)
    env["no_proxy"] = "127.0.0.1,localhost"
    env["NO_PROXY"] = "127.0.0.1,localhost"
    return env


def _start_native(
    tmp_path: Path, receiver_port: int, am_port: int
) -> tuple[subprocess.Popen[bytes], subprocess.Popen[bytes], int]:
    am_config = _write_alertmanager_config(
        tmp_path, f"http://127.0.0.1:{receiver_port}/webhook"
    )
    assert AM_BIN
    am_log = (tmp_path / "alertmanager.log").open("wb")
    am = subprocess.Popen(
        [
            AM_BIN,
            f"--config.file={am_config}",
            f"--storage.path={tmp_path / 'am-data'}",
            f"--web.listen-address=127.0.0.1:{am_port}",
            "--cluster.listen-address=",
        ],
        stdout=am_log,
        stderr=subprocess.STDOUT,
        env=_local_env(),
    )
    assert PROM_BIN
    prom_port = _free_port()
    rules = _write_rules(tmp_path)
    prom_config = _write_prometheus_config(tmp_path, am_port, str(rules))
    prom_log = (tmp_path / "prometheus.log").open("wb")
    evaluator = subprocess.Popen(
        [
            PROM_BIN,
            f"--config.file={prom_config}",
            f"--storage.tsdb.path={tmp_path / 'prom-data'}",
            f"--web.listen-address=127.0.0.1:{prom_port}",
        ],
        stdout=prom_log,
        stderr=subprocess.STDOUT,
        env=_local_env(),
    )
    return am, evaluator, prom_port


def _start_docker(
    tmp_path: Path, receiver_port: int, am_port: int
) -> tuple[str, str, int]:
    _ensure_image(PROM_IMAGE)
    _ensure_image(AM_IMAGE)
    token = uuid.uuid4().hex[:8]
    prom_name = f"tidal-prom-alert-{token}"
    am_name = f"tidal-am-alert-{token}"
    prom_port = _free_port()
    am_config = _write_alertmanager_config(
        tmp_path, f"http://host.docker.internal:{receiver_port}/webhook"
    )
    prom_config = _write_prometheus_config(
        tmp_path,
        am_port,
        "/etc/prometheus/rules.yml",
        alertmanager_host="host.docker.internal",
    )
    rules = _write_rules(tmp_path)
    _docker(
        "create", "--name", am_name,
        "-p", f"127.0.0.1:{am_port}:9093",
        "-v", f"{am_config}:/etc/alertmanager/alertmanager.yml:ro",
        "--add-host", "host.docker.internal:host-gateway",
        AM_IMAGE,
        "--config.file=/etc/alertmanager/alertmanager.yml",
        "--storage.path=/alertmanager",
        "--web.listen-address=0.0.0.0:9093",
    )
    _docker(
        "create", "--name", prom_name,
        "-p", f"127.0.0.1:{prom_port}:9090",
        "-v", f"{prom_config}:/etc/prometheus/prometheus.yml:ro",
        "-v", f"{rules}:/etc/prometheus/rules.yml:ro",
        "--add-host", "host.docker.internal:host-gateway",
        PROM_IMAGE,
        "--config.file=/etc/prometheus/prometheus.yml",
        "--storage.tsdb.path=/prometheus",
        "--web.listen-address=0.0.0.0:9090",
    )
    _docker("start", am_name, prom_name, timeout=300)
    return prom_name, am_name, prom_port


def _assert_payload(payload: dict[str, Any]) -> None:
    assert payload["receiver"] == "webhook"
    alert = payload["alerts"][0]
    assert alert["status"] == "firing"
    assert alert["labels"]["severity"] == "P1"
    assert alert["labels"]["service"] == "delivery-test"
    assert alert["annotations"]["summary"] == "alert delivery smoke"
    starts_at = datetime.fromisoformat(alert["startsAt"])
    assert time.time() - starts_at.timestamp() < 180


def test_rule_delivers_webhook_alert(tmp_path: Path) -> None:
    am_port = _free_port()
    with _Receiver() as receiver:
        processes: list[subprocess.Popen[bytes]] = []
        containers: list[str] = []
        try:
            if _native_mode():
                am, evaluator, prom_port = _start_native(
                    tmp_path, receiver.port, am_port
                )
                processes = [am, evaluator]
            else:
                prom_name, am_name, prom_port = _start_docker(
                    tmp_path, receiver.port, am_port
                )
                containers = [prom_name, am_name]
            _wait_http(f"http://127.0.0.1:{am_port}/-/healthy")
            if prom_port is not None:
                _wait_http(f"http://127.0.0.1:{prom_port}/-/ready")
            try:
                payload = receiver.wait_for_alert("TidalAlertDeliverySmoke")
            except AssertionError:
                for name in ("alertmanager.log", "prometheus.log"):
                    path = tmp_path / name
                    if path.is_file():
                        print(f"--- {name} ---")
                        print(path.read_text(errors="replace")[-4000:])
                raise
        finally:
            for process in processes:
                process.terminate()
            for process in processes:
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
            if containers:
                _docker("rm", "-f", *containers, check=False)
    _assert_payload(payload)


def test_repo_alertmanager_config_validates() -> None:
    config = PROM_DIR / "alertmanager" / "alertmanager-config.yaml"
    if AMTOOL_BIN:
        result = subprocess.run(
            [AMTOOL_BIN, "check-config", str(config)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    else:
        if DOCKER is None:
            pytest.skip("no amtool binary and no docker available")
        _ensure_image(AM_IMAGE)
        result = _docker(
            "run", "--rm", "--entrypoint", "amtool",
            "-v", f"{config}:/etc/alertmanager/alertmanager.yml:ro",
            AM_IMAGE,
            "check-config", "/etc/alertmanager/alertmanager.yml",
            check=False,
        )
    assert result.returncode == 0, result.stdout + result.stderr


def test_repo_rules_pass_promtool() -> None:
    rules = sorted(path.name for path in RULE_DIR.glob("*.yaml"))
    assert rules
    if PROMTOOL_BIN:
        result = subprocess.run(
            [PROMTOOL_BIN, "check", "rules", *[str(RULE_DIR / n) for n in rules]],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        tests_dir = PROM_DIR / "tests"
        verify = subprocess.run(
            [
                PROMTOOL_BIN,
                "test",
                "rules",
                "tidal-ha-rules-test.yaml",
                "tidal-rules-test.yaml",
            ],
            capture_output=True,
            text=True,
            timeout=240,
            check=False,
            cwd=str(tests_dir),
        )
        assert verify.returncode == 0, verify.stdout + verify.stderr
        return

    if DOCKER is None:
        pytest.skip("no promtool binary and no docker available")
    _ensure_image(PROM_IMAGE)
    check = _docker(
        "run", "--rm", "--entrypoint", "promtool",
        "-v", f"{RULE_DIR}:/rules:ro",
        PROM_IMAGE,
        "check", "rules", *[f"/rules/{name}" for name in rules],
        timeout=300,
        check=False,
    )
    assert check.returncode == 0, check.stdout + check.stderr
    verify = _docker(
        "run", "--rm", "--entrypoint", "promtool",
        "-w", "/p/tests",
        "-v", f"{PROM_DIR}:/p:ro",
        PROM_IMAGE,
        "test", "rules", "tidal-ha-rules-test.yaml", "tidal-rules-test.yaml",
        timeout=300,
        check=False,
    )
    assert verify.returncode == 0, verify.stdout + verify.stderr