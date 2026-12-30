"""仅供显式启用的本地演示。延迟与结果可通过固定示例复验。"""

import asyncio

from voice_agent.domain.conversation.order import OrderStatus


async def demo_order_lookup(order_id: str) -> OrderStatus:
    delay, status = {
        "1001": (1, OrderStatus.SHIPPED),
        "1002": (0.1, OrderStatus.PACKING),
        "1003": (3, OrderStatus.PACKING),
        "1004": (6, OrderStatus.SHIPPED),
    }.get(order_id, (1, OrderStatus.NOT_FOUND))
    await asyncio.sleep(delay)
    return status
