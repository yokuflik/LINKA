"""ADR 0109: AgentInvokeConsumer.run_forever reads only with a free slot and
never dispatches an entry it is already running. Runs against the real test
Redis; only process_entry (the turn itself) is replaced."""
import asyncio
import contextlib
import uuid
from collections import Counter

import pytest

from config import settings
from infra.redis.client import redis_client
from modules.agents import invoke_worker

pytestmark = pytest.mark.asyncio


class _FakeSession:
    async def rollback(self):
        pass


@contextlib.asynccontextmanager
async def _fake_session_scope():
    yield _FakeSession()


@pytest.fixture
def stream(monkeypatch):
    key = f"test_agent_invoke_{uuid.uuid4().hex}"
    monkeypatch.setattr("config.agent_settings.AGENT_INVOKE_STREAM_KEY", key)
    monkeypatch.setattr(invoke_worker, "session_scope", _fake_session_scope)
    return key


class _Consumer(invoke_worker.AgentInvokeConsumer):
    block_ms = 20
    claim_idle_ms = 100

    def __init__(self, turn_seconds: float, concurrency: int = 3, fail_first: bool = False):
        super().__init__(f"test-{uuid.uuid4().hex}", asyncio.Semaphore(concurrency))
        self.concurrency = concurrency
        self.turn_seconds = turn_seconds
        self.fail_first = fail_first
        self.runs = Counter()
        self.running = 0
        self.max_running = 0

    async def process_entry(self, session, fields):
        message_id = fields["message_id"]
        self.runs[message_id] += 1
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        try:
            await asyncio.sleep(self.turn_seconds)
            if self.fail_first and self.runs[message_id] == 1:
                raise RuntimeError("transient")
        finally:
            self.running -= 1


async def _add(stream: str, count: int) -> None:
    for i in range(count):
        await redis_client.xadd(stream, {"message_id": str(i)})


async def _wait_until(condition, timeout: float = 10.0) -> None:
    async with asyncio.timeout(timeout):
        while not await condition():
            await asyncio.sleep(0.02)


async def _pending(stream: str) -> int:
    return (await redis_client.xpending(stream, settings.AGENT_INVOKE_STREAM_GROUP))["pending"]


@contextlib.asynccontextmanager
async def _running(consumer, stream):
    stop = asyncio.Event()
    task = asyncio.create_task(consumer.run_forever(stop))
    try:
        yield stop, task
    finally:
        stop.set()
        await asyncio.wait_for(task, 10)
        await redis_client.delete(stream)


async def test_backlog_longer_than_claim_idle_runs_each_entry_once(stream):
    # 20 entries, 3 at a time, 50ms each: the last ones wait ~3x claim_idle_ms.
    consumer = _Consumer(turn_seconds=0.05)
    await _add(stream, 20)
    async with _running(consumer, stream):
        async def _all_done():
            return len(consumer.runs) == 20 and consumer.running == 0 and await _pending(stream) == 0
        await _wait_until(_all_done)
        await asyncio.sleep(0.3)  # room for a late duplicate to show up
    assert consumer.runs == Counter({str(i): 1 for i in range(20)})
    assert consumer.max_running == 3


async def test_turn_longer_than_claim_idle_is_not_dispatched_again(stream):
    consumer = _Consumer(turn_seconds=0.5)
    await _add(stream, 1)
    async with _running(consumer, stream):
        await asyncio.sleep(0.9)
    assert consumer.runs == Counter({"0": 1})


async def test_entries_beyond_capacity_stay_unread_for_other_workers(stream):
    busy = _Consumer(turn_seconds=0.4, concurrency=2)
    idle = _Consumer(turn_seconds=0.01, concurrency=2)
    await _add(stream, 5)
    async with _running(busy, stream):
        async def _full():
            return busy.running == 2
        await _wait_until(_full)
        assert await _pending(stream) == 2

        idle_stop = asyncio.Event()
        # Long idle time: this worker may only take entries nobody has read.
        idle.claim_idle_ms = 60_000
        idle_task = asyncio.create_task(idle.run_forever(idle_stop))
        async def _rest_taken():
            return sum(idle.runs.values()) == 3
        await _wait_until(_rest_taken, timeout=2)
        idle_stop.set()
        await asyncio.wait_for(idle_task, 10)
    assert not busy.runs.keys() & idle.runs.keys()


async def test_failed_entry_is_still_reclaimed_and_retried(stream):
    consumer = _Consumer(turn_seconds=0.01, fail_first=True)
    await _add(stream, 1)
    async with _running(consumer, stream):
        async def _acked_after_retry():
            return consumer.runs["0"] == 2 and await _pending(stream) == 0
        await _wait_until(_acked_after_retry)
    assert consumer.runs == Counter({"0": 2})


async def test_all_slots_are_returned_after_failures_and_redis_errors(stream, monkeypatch):
    consumer = _Consumer(turn_seconds=0.01, fail_first=True)
    real_claim = consumer._claim_stale
    calls = 0

    async def _flaky_claim(*args):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ConnectionError("redis blip")
        return await real_claim(*args)

    monkeypatch.setattr(consumer, "_claim_stale", _flaky_claim)
    await _add(stream, 2)
    async with _running(consumer, stream):
        async def _done():
            return min(consumer.runs["0"], consumer.runs["1"]) == 2 and await _pending(stream) == 0
        await _wait_until(_done)
    for _ in range(consumer.concurrency):
        await asyncio.wait_for(consumer._semaphore.acquire(), 0.1)
    assert consumer._semaphore.locked()


async def test_shutdown_with_all_slots_busy_finishes_running_turns_only(stream):
    consumer = _Consumer(turn_seconds=0.3, concurrency=1)
    await _add(stream, 3)
    async with _running(consumer, stream) as (stop, task):
        async def _started():
            return consumer.running == 1
        await _wait_until(_started)
        stop.set()
        await asyncio.wait_for(task, 5)
        assert sum(consumer.runs.values()) == 1
        assert await _pending(stream) == 0


async def test_claim_idle_exceeds_the_longest_possible_turn():
    assert settings.AGENT_INVOKE_STREAM_CLAIM_IDLE_MS / 1000 > (
        settings.AGENT_TURN_TIMEOUT_SECONDS + settings.AGENT_TURN_LOCK_TTL_MARGIN_SECONDS
    )
