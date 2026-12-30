import asyncio
import logging
from unittest.mock import AsyncMock

import pytest

from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.orders import OrderQueries
from voice_agent.domain.conversation.memory import Message
from voice_agent.domain.conversation.order import CLARIFY, PROMPTS, OrderStatus
from voice_agent.domain.scheduling.plan import Plan


@pytest.mark.parametrize("duration, triggered, status", [
    (0.499, False, OrderStatus.SHIPPED),
    (0.500, False, OrderStatus.SHIPPED),
    (0.550, True, OrderStatus.SHIPPED),
    (1, True, OrderStatus.SHIPPED),
    (3, True, OrderStatus.SHIPPED),
    (5, True, OrderStatus.SHIPPED),
    (5.001, True, OrderStatus.UNAVAILABLE),
])
async def test_order_boundaries(duration, triggered, status):
    now = 0.0
    release = asyncio.Event()
    budgets = []

    async def lookup(key):
        await release.wait()
        return OrderStatus.SHIPPED

    async def wait(pending, remaining):
        nonlocal now
        budgets.append(remaining)
        if duration <= now + remaining:
            now = duration
            release.set()
            await asyncio.wait(pending)
        else:
            now += remaining

    orders = OrderQueries(lookup, clock=lambda: now, wait=wait)
    try:
        item = orders.submit(1, ["1001"])
        assert (await item.prompt) == (PROMPTS[0] if triggered else None)
        assert await item.result == {"1001": status}
        assert budgets == ([0.5, 4.5] if triggered else [0.5])
    finally:
        await orders.close()


@pytest.mark.parametrize("duration, status", [
    (0.501, OrderStatus.PACKING), (5, OrderStatus.PACKING), (5.001, OrderStatus.UNAVAILABLE),
])
async def test_late_wakeup_uses_completion_timestamp_without_stale_prompt(duration, status):
    now = 0.0

    async def lookup(key):
        nonlocal now
        now = duration
        return OrderStatus.PACKING

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.wait(pending)
        now = 6

    orders = OrderQueries(lookup, clock=lambda: now, wait=wait)
    try:
        item = orders.submit(1, ["1002"])
        assert await item.prompt is None
        assert await item.result == {"1002": status}
    finally:
        await orders.close()


async def test_parallel_queries_rotate_once_per_batch_and_isolate_calls():
    now = 0.0
    calls = []

    async def lookup(key):
        calls.append(key)
        return OrderStatus.PACKING

    async def wait(pending, remaining):
        nonlocal now
        if remaining == 0.5:
            now += remaining
        else:
            await asyncio.wait(pending)

    for count in (3, 1):
        orders = OrderQueries(lookup, clock=lambda: now, wait=wait)
        for turn in range(count):
            item = orders.submit(turn, ["1002", "1002", "1003"])
            assert await item.prompt == PROMPTS[turn % len(PROMPTS)]
            assert len(await item.result) == 2
        await orders.close()
    assert calls == ["1002", "1003"] * 4


async def test_untrusted_results_and_errors_do_not_enter_answer_or_logs(caplog):
    async def lookup(key):
        if key == "1001":
            raise RuntimeError("private data")
        return "private data"

    caplog.set_level(logging.INFO)
    orders = OrderQueries(lookup)
    item = orders.submit(3, ["1001", "1002"])
    assert await item.prompt is None
    assert set((await item.result).values()) == {OrderStatus.UNAVAILABLE}
    await orders.close()
    assert "failed" in caplog.text and "private" not in caplog.text
    assert "1001" not in caplog.text and "1002" not in caplog.text


@pytest.mark.parametrize("phase", ["waiting", "prompt", "hangup"])
async def test_interrupt_or_close_wakes_consumers_and_reaps_lookup(phase):
    now = 0.0
    started, stopped = asyncio.Event(), asyncio.Event()

    async def lookup(key):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    async def wait(pending, remaining):
        nonlocal now
        if phase == "prompt" and now == 0:
            now = 0.5
        else:
            await asyncio.wait(pending)

    orders = OrderQueries(lookup, clock=lambda: now, wait=wait)
    scheduler = CallScheduler("test", Plan({}), AsyncMock(), orders=orders)
    reply = scheduler.begin("m", "查演示订单1001")
    item = reply.lookup_order(["1001"])
    async with asyncio.timeout(1):
        await started.wait()
        if phase == "prompt":
            assert await item.prompt == PROMPTS[0]
        if phase == "hangup":
            await scheduler.close()
        else:
            scheduler.finish("m", interrupted=True)
        with pytest.raises(asyncio.CancelledError):
            await item.result
        await stopped.wait()
        await scheduler.close()
        assert not orders._tasks
        assert item.prompt.done()
        assert scheduler.summary["batches"] == 0
        assert scheduler.summary["direct_answers"] == 0


async def test_request_requires_authorization_evidence_and_one_batch():
    lookup = AsyncMock(return_value=OrderStatus.PACKING)
    scheduler = CallScheduler("test", Plan({}), AsyncMock(), orders=OrderQueries(lookup))
    try:
        for i, args in enumerate(([], [None], ["1002"], ["1001", "1002"])):
            reply = scheduler.begin(str(i), "查演示订单1001")
            assert reply.lookup_order(args) is None
            scheduler.finish(str(i), interrupted=False)
        lookup.assert_not_awaited()
        reply = scheduler.begin("reply", "1001", (Message("q", "assistant", CLARIFY),))
        item = reply.lookup_order(["1001", "1001"])
        assert await item.result == {"1001": OrderStatus.PACKING}
        lookup.assert_awaited_once_with("1001")
        with pytest.raises(ValueError):
            await reply.request(["intent"])
    finally:
        await scheduler.close()
    disabled = CallScheduler("off", Plan({}), AsyncMock())
    try:
        assert disabled.begin("m", "查订单1001").lookup_order(["1001"]) is None
    finally:
        await disabled.close()


async def test_timeout_freezes_answer_before_late_return_and_close_retries_cancellation():
    now = 0.0
    started = asyncio.Event()
    cancelled = asyncio.Event()
    exited = asyncio.Event()

    async def lookup(key):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                exited.set()
                return OrderStatus.SHIPPED

    async def wait(pending, remaining):
        nonlocal now
        await started.wait()
        now += remaining

    orders = OrderQueries(lookup, clock=lambda: now, wait=wait)
    async with asyncio.timeout(1):
        item = orders.submit(1, ["1001"], message_id="query")
        assert await item.prompt == PROMPTS[0]
        result = await item.result
        await cancelled.wait()
        assert result["1001"] is OrderStatus.UNAVAILABLE
        item.cancel()
        record, = orders.history_before(2)
        assert record.outcome == "timeout" and record.status is None
        await orders.close()
        assert exited.is_set() and not orders._tasks
        assert record.outcome == "timeout" and record.status is None
        assert not orders.history_before(2)
        assert result["1001"] is OrderStatus.UNAVAILABLE
