"""按通话事件调度子智能体。同一阶段并行，阶段之间串行。"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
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
CacheKey = tuple[str, str, tuple[tuple[str, str], ...]]
DEFAULT_BACKUP_PROMPT = "抱歉，我暂时还无法确认这项信息。您还有别的问题吗？"
_MAX_JOBS = 16
_MAX_CACHE_ENTRIES = 128
_MAX_JOB_SECONDS = 5.0


class AgentTimeout(TimeoutError):
    """主智能体应直接播报预设话术，不再等候本轮结果。"""

    def __init__(self, backup_prompt: str) -> None:
        super().__init__("Child agent time budget exhausted")
        self.backup_prompt = backup_prompt


class AgentScheduler:
    """一个实例只服务于一通电话，子智能体不能直接操作语音会话。"""

    def __init__(
        self,
        agents: Mapping[str, ChildAgent],
        plans: Mapping[Trigger, Plan],
        *,
        timer_seconds: float = 30,
        every_turns: int = 3,
        timeout_ms: int = 500,
        backup_prompt: str = DEFAULT_BACKUP_PROMPT,
        cacheable: frozenset[str] = frozenset(),
        cache_ttl_seconds: float = 30,
    ) -> None:
        if not math.isfinite(timer_seconds) or timer_seconds <= 0:
            raise ValueError("timer_seconds must be finite and positive")
        if every_turns < 1:
            raise ValueError("every_turns must be positive")
        if not 300 <= timeout_ms <= 500:
            raise ValueError("timeout_ms must be between 300 and 500")
        if not backup_prompt.strip():
            raise ValueError("backup_prompt must not be blank")
        if not math.isfinite(cache_ttl_seconds) or cache_ttl_seconds <= 0:
            raise ValueError("cache_ttl_seconds must be finite and positive")
        if not cacheable.issubset(agents):
            raise ValueError("Unknown cacheable child agent")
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
        self._timeout = timeout_ms / 1000
        self._backup_prompt = backup_prompt.strip()
        self._cacheable = cacheable
        self._ttl = cache_ttl_seconds
        self._cache: OrderedDict[CacheKey, tuple[float, str | None]] = OrderedDict()
        self._jobs: dict[object, asyncio.Task[str | None]] = {}

    def _event(self, trigger: Trigger, text: str = "") -> CallEvent:
        assert self._started is not None
        return CallEvent(trigger, self._turn, time.monotonic() - self._started, text)

    async def connect(self) -> None:
        if self._closed or self._started is not None:
            return
        self._started = time.monotonic()
        self._pending.update(await self._lifecycle(Trigger.CONNECTED))
        if not self._closed and self._plans.get(Trigger.TIMER):
            self._timer = asyncio.create_task(self._tick(), name="call-timer")

    async def _tick(self) -> None:
        while not self._closed:
            await asyncio.sleep(self._timer_seconds)
            self._pending.update(await self._lifecycle(Trigger.TIMER))

    async def _lifecycle(self, trigger: Trigger) -> dict[str, str]:
        try:
            async with asyncio.timeout(self._timeout):
                return await self._dispatch(self._event(trigger))
        except TimeoutError:
            logger.warning("[Scheduler] event=%s timed out", trigger)
            return {}

    async def user_turn(self, text: str) -> dict[str, str]:
        if self._closed or not text.strip():
            return {}
        started = time.monotonic()
        deadline = started + self._timeout
        # 客户可能在等待主叫就绪的协程恢复之前就说话。
        await self.connect()
        if self._closed:
            return {}
        self._turn += 1
        events = [self._event(Trigger.USER_TURN, text)]
        if self._turn % self._every_turns == 0:
            events.append(self._event(Trigger.ROUND, text))
        advice, self._pending = self._pending, {}
        try:
            for event in events:
                advice.update(await self._dispatch(event, deadline=deadline))
        except AgentTimeout:
            logger.warning(
                "[Scheduler] backupPrompt turn=%d budget_ms=%d elapsed_ms=%.1f",
                events[0].turn, self._timeout * 1000, (time.monotonic() - started) * 1000,
            )
            raise
        return advice

    async def _dispatch(
        self, event: CallEvent, *, deadline: float | None = None
    ) -> dict[str, str]:
        logger.info("[Scheduler] event=%s turn=%d", event.trigger, event.turn)
        results: dict[str, str] = {}
        for stage in self._plans.get(event.trigger, ()):
            inputs = MappingProxyType(results.copy())
            if deadline is None:
                outputs = await asyncio.gather(
                    *(self._invoke(name, event, inputs) for name in stage)
                )
            else:
                outputs = await self._turn_stage(stage, event, inputs, deadline)
            for name, value in zip(stage, outputs, strict=True):
                if value:
                    results[name] = value
        return results

    async def _turn_stage(
        self,
        stage: tuple[str, ...],
        event: CallEvent,
        inputs: Mapping[str, str],
        deadline: float,
    ) -> list[str | None]:
        if time.monotonic() >= deadline or self._closed:
            raise AgentTimeout(self._backup_prompt)
        values: dict[str, str | None] = {}
        waiting: dict[str, asyncio.Task[str | None]] = {}
        started: list[asyncio.Task[str | None]] = []
        for name in stage:
            key = None
            if event.trigger == Trigger.USER_TURN and name in self._cacheable:
                key = (name, event.text, tuple(inputs.items()))
                cached = self._cache.get(key)
                if cached is not None and cached[0] > time.monotonic():
                    self._cache.move_to_end(key)
                    values[name] = cached[1]
                    continue
                self._cache.pop(key, None)
                if key in self._jobs:
                    waiting[name] = self._jobs[key]
                    continue

            if len(self._jobs) >= _MAX_JOBS:
                raise AgentTimeout(self._backup_prompt)
            job_id = key if key is not None else object()
            task = asyncio.create_task(
                self._invoke(name, event, inputs, key), name=f"child-{name}"
            )
            self._jobs[job_id] = waiting[name] = task
            started.append(task)
            task.add_done_callback(lambda _, job_id=job_id: self._jobs.pop(job_id, None))

        if waiting:
            # wait 到期只停止等待。已启动的慢任务可继续填充缓存，不能回写当前回复。
            try:
                _, pending = await asyncio.wait(
                    waiting.values(), timeout=max(0, deadline - time.monotonic())
                )
            except asyncio.CancelledError:
                # 插话只取消本轮启动的子任务，不取消前一轮留在后台的共享任务。
                for task in started:
                    task.cancel()
                await asyncio.gather(*started, return_exceptions=True)
                raise
            if pending or time.monotonic() > deadline:
                raise AgentTimeout(self._backup_prompt)
            values.update((name, task.result()) for name, task in waiting.items())
        return [values[name] for name in stage]

    async def _invoke(
        self, name: str, event: CallEvent, inputs: Mapping[str, str], key: CacheKey | None = None
    ) -> str | None:
        try:
            async with asyncio.timeout(_MAX_JOB_SECONDS):
                value = await self._agents[name](event, inputs)
            if key is not None and not self._closed:
                self._cache[key] = (time.monotonic() + self._ttl, value)
                if len(self._cache) > _MAX_CACHE_ENTRIES:
                    self._cache.popitem(last=False)
            return value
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
        jobs = list(self._jobs.values())
        for task in jobs:
            task.cancel()
        await asyncio.gather(*jobs, return_exceptions=True)
        self._jobs.clear()
        self._cache.clear()
        if self._started is not None:
            await self._lifecycle(Trigger.HANGUP)
        self._pending.clear()
