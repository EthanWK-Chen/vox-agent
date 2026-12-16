"""子智能体等待预算、后台执行和会话级缓存。"""

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from voice_agent.call_assistants import build_scheduler
from voice_agent.scheduling import AgentScheduler, AgentTimeout, Trigger


def make_scheduler(child, **options):
    return AgentScheduler(
        {"child": child}, {Trigger.USER_TURN: (("child",),)},
        cacheable=frozenset({"child"}), **options,
    )


@pytest.mark.parametrize("settings", [
    {"VOICE_AGENT_CHILD_TIMEOUT_MS": "299"},
    {"VOICE_AGENT_CHILD_TIMEOUT_MS": "501"},
    {"VOICE_AGENT_BACKUP_PROMPT": " "},
    {"VOICE_AGENT_CACHE_TTL_SECONDS": "0"},
])
def test_invalid_child_settings(settings) -> None:
    with pytest.raises(ValueError):
        build_scheduler(settings)


async def test_total_deadline_includes_serial_stages_and_round_tasks() -> None:
    order = []

    async def slow(event, inputs):
        order.append(event.trigger)
        await asyncio.sleep(0.12)
        return "ok"

    scheduler = AgentScheduler(
        {"first": slow, "second": slow, "round": slow, "late": slow},
        {
            Trigger.USER_TURN: (("first",), ("second",)),
            Trigger.ROUND: (("round",), ("late",)),
        },
        every_turns=1, timeout_ms=300, backup_prompt="未确认。",
    )
    try:
        start = time.monotonic()
        with pytest.raises(AgentTimeout) as exc:
            await scheduler.user_turn("请问")
        assert exc.value.backup_prompt == "未确认。"
        assert 0.28 <= time.monotonic() - start < 0.44
        assert order == [Trigger.USER_TURN, Trigger.USER_TURN, Trigger.ROUND]
    finally:
        await scheduler.aclose()


async def test_timed_out_job_is_reused_and_cancelled_on_hangup() -> None:
    stopped = asyncio.Event()
    calls = 0

    async def child(event, inputs):
        nonlocal calls
        calls += 1
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    scheduler = make_scheduler(child, timeout_ms=300)
    try:
        with pytest.raises(AgentTimeout):
            await scheduler.user_turn("同一个问题")
        assert not stopped.is_set()
        second = asyncio.create_task(scheduler.user_turn("同一个问题"))
        await asyncio.sleep(0.03)
        second.cancel()
        with pytest.raises(asyncio.CancelledError):
            await second
        assert not stopped.is_set()
        assert calls == 1
    finally:
        await scheduler.aclose()
    assert stopped.is_set()


async def test_interruption_cancels_foreground_job() -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def child(event, inputs):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    scheduler = make_scheduler(child)
    try:
        turn = asyncio.create_task(scheduler.user_turn("未完成"))
        await asyncio.wait_for(started.wait(), timeout=1)
        turn.cancel()
        with pytest.raises(asyncio.CancelledError):
            await turn
        assert stopped.is_set()
    finally:
        await scheduler.aclose()


async def test_cache_expiry_call_isolation_and_no_error_caching() -> None:
    worker = AsyncMock(side_effect=[ValueError, "A", "B", "C"])
    first = make_scheduler(worker, cache_ttl_seconds=0.05)
    other = make_scheduler(worker)
    try:
        assert await first.user_turn("问题") == {}
        assert await first.user_turn("问题") == {"child": "A"}
        assert await first.user_turn("问题") == {"child": "A"}
        assert await other.user_turn("问题") == {"child": "B"}
        await asyncio.sleep(0.06)
        assert await first.user_turn("问题") == {"child": "C"}
        assert worker.await_count == 4
    finally:
        await first.aclose()
        await other.aclose()


async def test_cache_key_includes_previous_results_and_excludes_round_events() -> None:
    first = AsyncMock(side_effect=["A", "B", "A"])
    child = AsyncMock(side_effect=["C", "D"])
    recap = AsyncMock(return_value=None)
    scheduler = AgentScheduler(
        {"first": first, "child": child, "recap": recap},
        {Trigger.USER_TURN: (("first",), ("child",)), Trigger.ROUND: (("recap",),)},
        every_turns=1, cacheable=frozenset({"child", "recap"}),
    )
    try:
        for expected in ("C", "D", "C"):
            assert (await scheduler.user_turn("问题"))["child"] == expected
        assert first.await_count == recap.await_count == 3
        assert child.await_count == 2
    finally:
        await scheduler.aclose()
