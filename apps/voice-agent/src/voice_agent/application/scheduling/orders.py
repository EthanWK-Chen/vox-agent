"""业务查询的两个时间点共享提交时钟。播放提示不会阻塞查询结算。"""

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from itertools import cycle
import logging
import time
from typing import Literal

from voice_agent.application.ports.orders import OrderLookup
from voice_agent.domain.conversation.order import OrderStatus, PROMPTS

logger = logging.getLogger(__name__)
PROMPT_DELAY = 0.5
QUERY_LIMIT = 5.0
_HISTORY_LIMIT = 8
_Result = tuple[float, OrderStatus]
_Pending = set[asyncio.Task[_Result]]


async def _wait(pending: _Pending, remaining: float) -> None:
    await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)


@dataclass(slots=True)
class OrderExecution:
    """一次已校验的演示查单。结算独立于提示合成和播放确认。"""

    turn: int
    message_id: str
    order_id: str
    outcome: Literal["pending", "completed", "failed", "timeout", "cancelled"] = "pending"
    status: OrderStatus | None = None

    def cancel(self) -> None:
        if self.outcome == "pending":
            self.outcome = "cancelled"


@dataclass(frozen=True, slots=True)
class OrderWait:
    prompt: asyncio.Future[str | None]
    result: asyncio.Task[dict[str, OrderStatus]]
    execution: OrderExecution | None

    def cancel(self) -> None:
        if self.execution:
            self.execution.cancel()
        self.prompt.cancel()
        self.result.cancel()


class OrderQueries:
    """每通电话独立轮换话术，保留底层查询直至退出，超时后不再采纳结果。"""

    def __init__(
        self, lookup: OrderLookup, *, prompts: tuple[str, ...] = PROMPTS,
        clock: Callable[[], float] = time.monotonic,
        wait: Callable[[_Pending, float], Awaitable[None]] = _wait,
    ) -> None:
        if not prompts:
            raise ValueError("expected at least one order prompt")
        self._lookup = lookup
        self._prompts = cycle(prompts)
        self._clock = clock
        self._wait = wait
        self._tasks: set[asyncio.Task] = set()
        self._history: deque[OrderExecution] = deque(maxlen=_HISTORY_LIMIT)
        self._closed = False

    def _track(self, task: asyncio.Task) -> None:
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def history_before(self, turn: int) -> tuple[OrderExecution, ...]:
        return tuple(item for item in self._history if item.turn < turn and item.outcome != "pending")

    def submit(
        self, turn: int, order_ids: Iterable[str], *, call_id: str = "-", message_id: str | None = None,
    ) -> OrderWait:
        if self._closed:
            raise asyncio.CancelledError
        started = self._clock()
        prompt = asyncio.get_running_loop().create_future()
        orders = tuple(dict.fromkeys(order_ids))
        if not orders:
            raise ValueError("empty order batch")
        execution = None
        if message_id is not None:
            # 演示只允许客户明确提供的唯一单号，批量计时测试没有客户消息。
            order_id, = orders
            execution = OrderExecution(turn, message_id, order_id)
            self._history.append(execution)
        task = asyncio.create_task(self._run(call_id, turn, orders, started, prompt, execution))
        self._track(task)

        def settled(done: asyncio.Task) -> None:
            if execution and done.cancelled():
                execution.cancel()
            if not prompt.done():
                if done.cancelled():
                    prompt.cancel()
                else:
                    prompt.set_result(None)

        task.add_done_callback(settled)
        return OrderWait(prompt, task, execution)

    async def _execute(self, order_id: str) -> _Result:
        try:
            status = await self._lookup(order_id)
            if not isinstance(status, OrderStatus):
                status = OrderStatus.UNAVAILABLE
        except Exception:
            status = OrderStatus.UNAVAILABLE
        return self._clock(), status

    async def _run(
        self, call_id: str, turn: int, orders: tuple[str, ...], started: float,
        prompt: asyncio.Future[str | None], execution: OrderExecution | None,
    ) -> dict[str, OrderStatus]:
        deadline = started + QUERY_LIMIT
        trigger = started + PROMPT_DELAY
        if self._closed:
            raise asyncio.CancelledError
        jobs = {key: asyncio.create_task(self._execute(key)) for key in orders}
        for job in jobs.values():
            self._track(job)
        outcome: Literal["cancelled", "completed", "failed", "timeout"] = "cancelled"
        try:
            while True:
                pending = {job for job in jobs.values() if not job.done()}
                now = self._clock()
                if not pending or now >= deadline:
                    break
                if not prompt.done() and now >= trigger:
                    prompt.set_result(next(self._prompts))
                    logger.info("[Tool] turn=%d event=prompt_triggered elapsed_ms=%.1f call_id=%s",
                                turn, (now - started) * 1000, call_id)
                await self._wait(pending, (deadline if prompt.done() else trigger) - now)

            results = {}
            outcome = "completed"
            for key, job in jobs.items():
                if job.done() and not job.cancelled():
                    ended, status = job.result()
                    if ended <= deadline:
                        results[key] = status
                        if status is OrderStatus.UNAVAILABLE and outcome != "timeout":
                            outcome = "failed"
                        continue
                results[key] = OrderStatus.UNAVAILABLE
                outcome = "timeout"
            if execution and execution.outcome == "pending":
                execution.outcome = outcome
                if outcome == "completed":
                    execution.status = results[execution.order_id]
            return results
        finally:
            for job in jobs.values():
                if not job.done():
                    job.cancel()
            logger.info("[Tool] turn=%d outcome=%s progress=%s elapsed_ms=%.1f call_id=%s",
                        turn, outcome, "triggered" if prompt.done() and not prompt.cancelled()
                        else "skipped", (self._clock() - started) * 1000, call_id)

    async def close(self) -> None:
        self._closed = True
        self._history.clear()
        pending = self._tasks.copy()
        for _ in range(2):
            if not pending:
                return
            for task in pending:
                task.cancel()
            _, pending = await asyncio.wait(pending, timeout=0.2)
        if pending:
            logger.warning("[Tool] cleanup_timeout pending=%d", len(pending))
