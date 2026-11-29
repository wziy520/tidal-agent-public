"""The shipped SDK example must run against the in-process mock."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

PLATFORM = Path(__file__).resolve().parents[2]
SCRIPT = PLATFORM.parent / "scripts" / "sdk_example.py"


def test_sdk_example_mock_runs_end_to_end() -> None:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--mock"],
        cwd=PLATFORM,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    summary = json.loads(result.stdout)
    assert summary["pat"].startswith("pat_emp1_") or summary["pat"].startswith("pat_")
    assert summary["connector_id"] == "A01"
    assert summary["task_state"] == "SUCCEEDED"
    assert summary["result_uri"].startswith("s3://tidal-artifacts/")
    assert summary["distributions"][0]["state"] == "delivered"