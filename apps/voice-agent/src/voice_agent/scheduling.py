"""按通话事件调度子智能体。同一阶段并行，阶段之间串行。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
import logging
import math
import time
from types import MappingProxyType

logger = logging.getLogger(__name__)


class Trigger(StrEnum):
    CONNECTED = "connected"
    USER_TURN = "user_turn"
    TIMER = "timer"
    ROUND = "round"
    HANGUP = "hangup"


@dataclass(frozen=True, slots=True)
class CallEvent:
    trigger: Trigger
    turn: int
    elapsed_seconds: float
    text: str = ""


ChildAgent = Callable[[CallEvent, Mapping[str, str]], Awaitable[str | None]]
Plan = tuple[tuple[str, ...], ...]


class AgentScheduler:
    """一个实例只服务于一通电话，子智能体不能直接操作语音会话。"""

    def __init__(
        self,
        agents: Mapping[str, ChildAgent],
        plans: Mapping[Trigger, Plan],
        *,
        timer_seconds: float = 30,
        every_turns: int = 3,
    ) -> None:
        if not math.isfinite(timer_seconds) or timer_seconds <= 0:
            raise ValueError("timer_seconds must be finite and positive")
        if every_turns < 1:
            raise ValueError("every_turns must be positive")
        for trigger, stages in plans.items():
            seen: set[str] = set()
            for stage in stages:
                if not stage:
                    raise ValueError(f"Empty stage for {trigger}")
                for name in stage:
                    if name not in agents or name in seen:
                        raise ValueError(f"Unknown or duplicate agent {name!r} for {trigger}")
                    seen.add(name)

        self._agents = dict(agents)
        self._plans = dict(plans)
        self._timer_seconds = timer_seconds
        self._every_turns = every_turns
        self._timer: asyncio.Task[None] | None = None
        self._started: float | None = None
        self._closed = False
        self._turn = 0
        self._pending: dict[str, str] = {}

    def _event(self, trigger: Trigger, text: str = "") -> CallEvent:
        assert self._started is not None
        return CallEvent(trigger, self._turn, time.monotonic() - self._started, text)

    async def connect(self) -> None:
        if self._closed or self._started is not None:
            return
        self._started = time.monotonic()
        self._pending.update(await self._dispatch(self._event(Trigger.CONNECTED)))
        if not self._closed and self._plans.get(Trigger.TIMER):
            self._timer = asyncio.create_task(self._tick(), name="call-timer")

    async def _tick(self) -> None:
        while not self._closed:
            await asyncio.sleep(self._timer_seconds)
            self._pending.update(await self._dispatch(self._event(Trigger.TIMER)))

    async def user_turn(self, text: str) -> dict[str, str]:
        if self._closed or not text.strip():
            return {}
        # 客户可能在等待主叫就绪的协程恢复之前就说话。
        await self.connect()
        if self._closed:
            return {}
        self._turn += 1
        events = [self._event(Trigger.USER_TURN, text)]
        if self._turn % self._every_turns == 0:
            events.append(self._event(Trigger.ROUND, text))
        advice, self._pending = self._pending, {}
        for event in events:
            advice.update(await self._dispatch(event))
        return advice

    async def _dispatch(self, event: CallEvent) -> dict[str, str]:
        logger.info("[Scheduler] event=%s turn=%d", event.trigger, event.turn)
        results: dict[str, str] = {}
        for stage in self._plans.get(event.trigger, ()):
            inputs = MappingProxyType(results.copy())
            outputs = await asyncio.gather(
                *(self._invoke(name, event, inputs) for name in stage)
            )
            for name, value in zip(stage, outputs, strict=True):
                if value:
                    results[name] = value
        return results

    async def _invoke(
        self, name: str, event: CallEvent, inputs: Mapping[str, str]
    ) -> str | None:
        try:
            return await self._agents[name](event, inputs)
        except Exception:
            logger.exception("[Scheduler] agent=%s event=%s failed", name, event.trigger)
            return None

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._timer is not None:
            self._timer.cancel()
            await asyncio.gather(self._timer, return_exceptions=True)
        if self._started is not None:
            await self._dispatch(self._event(Trigger.HANGUP))
        self._pending.clear()
