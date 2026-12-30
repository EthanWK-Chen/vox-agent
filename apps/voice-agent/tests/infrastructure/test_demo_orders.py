import asyncio
from unittest.mock import AsyncMock

import pytest

from voice_agent.domain.conversation.order import OrderStatus
from voice_agent.infrastructure.demo_orders import demo_order_lookup


@pytest.mark.parametrize("order, delay, expected", [
    ("1001", 1, OrderStatus.SHIPPED),
    ("1002", 0.1, OrderStatus.PACKING),
    ("1003", 3, OrderStatus.PACKING),
    ("1004", 6, OrderStatus.SHIPPED),
    ("9999", 1, OrderStatus.NOT_FOUND),
])
async def test_demo_lookup(monkeypatch, order, delay, expected):
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    assert await demo_order_lookup(order) is expected
    sleep.assert_awaited_once_with(delay)


async def test_demo_lookup_is_cancellable():
    task = asyncio.create_task(demo_order_lookup("1004"))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
