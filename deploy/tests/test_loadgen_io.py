"""Thin I/O adapters and CLI guards for loadgen (kept out of the pure suite)."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from loadgen.cli import main, resolve_scenario
from loadgen.collector import parse_prometheus_text
from loadgen.generator import load_profile
from loadgen.model import LoadProfile
from loadgen.submitter import HttpSubmitter, InMemorySubmitter


class FakeResponse:
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


class FakeClient:
    def __init__(self, responses: list[object]) -> None:
        self.responses = responses
        self.calls = 0

    async def post(self, url: str, json=None, headers=None):
        self.calls += 1
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return FakeResponse(int(item))

    async def aclose(self) -> None:
        return None


def _task():
    from loadgen.generator import build_arrival_plan

    profile = LoadProfile(tasks=1, rate_per_s=1.0, burst_rate_per_s=1.0, steady_s=1)
    return build_arrival_plan(profile).tasks[0]


def test_parse_prometheus_text() -> None:
    payload = (
        "# HELP tidal_queue_depth queue depth\n"
        "# TYPE tidal_queue_depth gauge\n"
        'tidal_queue_depth{scope="global",tenant="t1"} 42\n'
        "tidal_headroom 0.5\n"
        "not-a-sample\n"
        'bad_value{label="x"} NaNQ'
    )
    samples = parse_prometheus_text(payload)
    assert len(samples) == 2
    assert samples[0].name == "tidal_queue_depth"
    assert dict(samples[0].labels) == {"scope": "global", "tenant": "t1"}
    assert samples[0].value == 42.0
    assert samples[1].name == "tidal_headroom"


def test_http_submitter_success_duplicate_and_failure() -> None:
    task = _task()

    async def scenario() -> None:
        success = HttpSubmitter(
            "http://api", "token", client=FakeClient([201])
        )
        stats = await success.submit_all([task])
        assert stats.submitted == 1 and stats.failed == 0

        duplicate = HttpSubmitter(
            "http://api", "token", client=FakeClient([409])
        )
        stats = await duplicate.submit_all([task])
        assert stats.duplicates == 1 and stats.submitted == 0

        bad_request = HttpSubmitter(
            "http://api", "token", client=FakeClient([400])
        )
        stats = await bad_request.submit_all([task])
        assert stats.failed == 1

        retry = HttpSubmitter(
            "http://api", "token", max_retries=2, client=FakeClient([500, 201])
        )
        stats = await retry.submit_all([task])
        assert stats.submitted == 1

        network = HttpSubmitter(
            "http://api",
            "token",
            max_retries=1,
            client=FakeClient([httpx.ConnectError("boom"), 201]),
        )
        stats = await network.submit_all([task])
        assert stats.submitted == 1

        broken = HttpSubmitter(
            "http://api", "token", client=FakeClient([RuntimeError("nope")])
        )
        stats = await broken.submit_all([task])
        assert stats.failed == 1

        twice = HttpSubmitter(
            "http://api", "token", client=FakeClient([201])
        )
        await twice.submit_all([task])
        stats = await twice.submit_all([task])
        assert stats.duplicates == 1

    asyncio.run(scenario())


def test_http_submitter_validation() -> None:
    with pytest.raises(ValueError):
        HttpSubmitter("http://api", "t", concurrency=0)
    with pytest.raises(ValueError):
        HttpSubmitter("http://api", "t", max_retries=-1)


def test_in_memory_submitter_validation() -> None:
    with pytest.raises(ValueError):
        asyncio.run(InMemorySubmitter().submit_all([], concurrency=0))


def test_real_mode_guards() -> None:
    assert main(["--mode", "real", "--context", "gpu-prod-1", "--token", "x"]) == 2
    assert main(["--mode", "real", "--context", "staging", "--token", ""]) == 2


def test_unknown_scenario_and_non_mapping_profile() -> None:
    with pytest.raises(SystemExit):
        resolve_scenario("does-not-exist")
    with pytest.raises(TypeError):
        load_profile(["not", "a", "mapping"])  # type: ignore[arg-type]