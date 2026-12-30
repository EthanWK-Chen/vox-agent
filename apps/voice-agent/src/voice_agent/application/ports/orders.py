"""异步查询只返回可验证的订单状态，适配器不能自行播报。"""

from dataclasses import dataclass
from typing import Literal, Protocol

from voice_agent.domain.conversation.order import OrderStatus


class OrderLookup(Protocol):
    async def __call__(self, order_id: str) -> OrderStatus: ...


ORDER_AUDIO = "vox.order_audio"


@dataclass(frozen=True, slots=True)
class OrderAudio:
    """只随每段第一帧传递，不携带查询参数或正文。"""

    turn: int
    phase: Literal["prompt", "answer"]
    speech_ended_at: float | None
    call_id: str
