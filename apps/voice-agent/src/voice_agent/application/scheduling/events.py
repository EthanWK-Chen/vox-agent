"""业务事件同步登记任务，观测通知单独排队，两者不互相等待。"""

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Literal

from voice_agent.domain.scheduling.plan import EventKind


@dataclass(frozen=True, slots=True)
class CallEvent:
    call_id: str
    sequence: int
    kind: EventKind
    turn: int
    elapsed_ms: int
    period: int = 0


@dataclass(frozen=True, slots=True)
class OrderDecision:
    """一次主模型请求的诊断摘要。只传递固定分类和计数。"""

    phase: str
    evidence: str
    repeated: bool
    offered: tuple[str, ...]
    response: str
    tools: tuple[str, ...]
    calls: int
    ignored: int
    action: str
    reason: str
    fallback: str
    text_chars: int
    draft_signals: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RuntimeEvent:
    call_id: str
    kind: Literal[
        "speech_interrupted", "order_decision", "agent_started", "agent_completed", "agent_failed",
        "agent_rejected", "agent_cancelled", "agent_execution_timeout",
        "agent_timeout", "agent_fallback",
        "cache_hit", "cache_miss", "cache_evicted", "cache_bypassed",
    ]
    timestamp: float
    turn: int
    task_id: str
    agent: str | None = None
    elapsed_ms: int | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    error: str | None = None
    reason: str | None = None
    limit_ms: int | None = None
    lookup_us: int | None = None
    batch_id: str | None = None
    required: bool | None = None
    decision: OrderDecision | None = field(default=None, repr=False)


Observer = Callable[[RuntimeEvent], Awaitable[None]]


class RuntimeEvents:
    def __init__(
        self, call_id: str, observers: tuple[Observer, ...] = (), *, capacity: int = 128
    ) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be positive")
        self.call_id = call_id
        self.dropped = 0
        self._observers = observers
        self._queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue(capacity)
        self._consumer: asyncio.Task | None = None
        self._interruptions: set[str] = set()

    def interrupted(self, speech_id: str, turn: int) -> None:
        if self._observers and speech_id not in self._interruptions:
            self._interruptions.add(speech_id)
            self.publish("speech_interrupted", turn, speech_id)

    def publish(self, kind, turn: int, task_id: str, **details) -> None:
        if not self._observers:
            return
        if self._consumer is None:
            self._consumer = asyncio.create_task(self._consume())
        event = RuntimeEvent(self.call_id, kind, time.monotonic(), turn, task_id, **details)
        try:
            self._queue.put_nowait(event)
        except asyncio.QueueFull:
            self.dropped += 1

    async def _consume(self) -> None:
        while True:
            event = await self._queue.get()
            for observer in self._observers:
                try:
                    await observer(event)
                except Exception:
                    # 遥测异常不向分析任务传播，也不生成另一条失败通知。
                    continue

    async def close(self) -> None:
        self._observers = ()
        self._interruptions.clear()
        if self._consumer is not None:
            self._consumer.cancel()
            await asyncio.gather(self._consumer, return_exceptions=True)
            self._consumer = None
        while not self._queue.empty():
            self._queue.get_nowait()
