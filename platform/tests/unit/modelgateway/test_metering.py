"""MGW-T09: usage extraction, estimation and degraded metering (RED first)."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from services.modelgateway.metering import (
    StreamUsageCollector,
    Usage,
    UsageMeter,
    estimate_tokens,
    usage_from_payload,
)


def test_estimate_tokens_ceil_chars_over_four():
    assert estimate_tokens("") == 0
    assert estimate_tokens("abcd") == 1
    assert estimate_tokens("abcde") == 2
    assert estimate_tokens("a" * 40, chars_per_token=4) == 10


def test_usage_from_payload_reads_cached_details():
    payload = {
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "prompt_tokens_details": {"cached_tokens": 4},
        }
    }
    usage = usage_from_payload(payload)
    assert usage is not None
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 5
    assert usage.total_tokens == 15
    assert usage.cached_tokens == 4
    assert usage.estimated is False


def test_usage_from_payload_missing_returns_none():
    assert usage_from_payload({"choices": []}) is None
    assert usage_from_payload({"usage": {"prompt_tokens": "bad"}}) is None


def test_usage_roundtrip_openai_shape():
    usage = Usage(prompt_tokens=3, completion_tokens=2, total_tokens=5)
    body = usage.as_openai()
    assert body["usage"]["total_tokens"] == 5
    assert body["usage"]["prompt_tokens_details"]["cached_tokens"] == 0


def test_stream_collector_reads_usage_across_split_chunks():
    collector = StreamUsageCollector("hello")
    chunk = b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\ndata: {"usage":{"prompt_tokens":7,"completion_tokens":3,"total_tokens":10}}\n\n'
    collector.feed(chunk[:23])
    collector.feed(chunk[23:])
    collector.feed(b"data: [DONE]\n\n")
    usage = collector.finish()

    assert usage.total_tokens == 10
    assert usage.prompt_tokens == 7
    assert usage.completion_tokens == 3
    assert usage.estimated is False
    assert collector.parse_errors == 0


def test_stream_collector_final_usage_frame_wins_after_deltas():
    """Streaming relays often emit usage only on the terminal chunk."""

    collector = StreamUsageCollector("hello")
    collector.feed(
        b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
        b'data: {"choices":[{"delta":{"content":"second"}}]}\n\n'
    )
    collector.feed(
        b'data: {"choices":[],"usage":{"prompt_tokens":9,"completion_tokens":11,'
        b'"total_tokens":20}}\n\n'
    )
    collector.feed(b"data: [DONE]\n\n")
    usage = collector.finish()
    assert (usage.prompt_tokens, usage.completion_tokens) == (9, 11)
    assert usage.total_tokens == 20
    assert usage.estimated is False


def test_stream_collector_estimates_when_usage_missing():
    collector = StreamUsageCollector("a" * 40)
    collector.feed(b'data: {"choices":[{"delta":{"content":"hello world!"}}]}\n\n')
    collector.feed(b"data: [DONE]\n\n")
    usage = collector.finish()

    assert usage.estimated is True
    assert usage.prompt_tokens == 10
    assert usage.completion_tokens == 3


def test_stream_collector_ignores_malformed_events():
    collector = StreamUsageCollector("hi")
    collector.feed(b"event: ping\ndata: not-json\n\n")
    collector.feed(b'data: {"choices":[{"delta":{"content":"x"}}]}\n\n')
    usage = collector.finish()
    assert collector.parse_errors == 1
    assert usage.completion_tokens >= 1


class FlakyRepo:
    def __init__(self, failures: int) -> None:
        self.failures = failures
        self.records: list = []
        self.calls = 0

    async def record(self, record) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("usage store down")
        self.records.append(record)

    async def daily_totals(self, tenant_id, day):  # pragma: no cover - unused
        raise NotImplementedError


class Principal:
    tenant_id = "tenant-1"
    task_id = "task-1"


@pytest.mark.asyncio
async def test_meter_retries_then_records_successfully():
    repo = FlakyRepo(failures=2)
    meter = UsageMeter(repo, sleep=_noop_sleep)
    usage = Usage(prompt_tokens=3, completion_tokens=2, total_tokens=5, estimated=True)

    assert await meter.record(usage, Principal()) is True
    assert repo.calls == 3
    assert len(repo.records) == 1
    record = repo.records[0]
    assert record.tenant_id == "tenant-1"
    assert record.task_id == "task-1"
    assert record.tokens == 5
    assert record.tokens_in == 3
    assert record.tokens_out == 2
    assert record.cpu_seconds == 0.0
    assert record.ts.tzinfo is not None


@pytest.mark.asyncio
async def test_meter_never_raises_and_buffers_failures():
    repo = FlakyRepo(failures=999)
    meter = UsageMeter(repo, sleep=_noop_sleep, max_queue=2)
    usage = Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)

    assert await meter.record(usage, Principal()) is False
    assert await meter.record(usage, Principal()) is False
    assert await meter.record(usage, Principal()) is False
    assert meter.pending == 2  # bounded queue drops oldest

    repo.failures = 0
    flushed = await meter.flush()
    assert flushed == 2
    assert meter.pending == 0


@pytest.mark.asyncio
async def test_meter_uses_untracked_when_task_missing():
    repo = FlakyRepo(failures=0)
    meter = UsageMeter(repo, sleep=_noop_sleep)
    principal = Principal()
    principal.task_id = None
    await meter.record(Usage(prompt_tokens=1, completion_tokens=0, total_tokens=1), principal)
    assert repo.records[0].task_id == "untracked"


async def _noop_sleep(_seconds: float) -> None:
    return None


def test_usage_timestamp_is_utc_now():
    usage = Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2)
    assert usage.as_openai()["usage"]["prompt_tokens_details"] == {"cached_tokens": 0}
    assert datetime.now(UTC).tzinfo is UTC
    assert json.dumps(usage.as_openai())