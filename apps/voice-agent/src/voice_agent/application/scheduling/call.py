"""每通电话独占事件序号、轮次、计时器和分析任务。"""

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence

from voice_agent.application.ports.analysis import Analyzer
from voice_agent.application.scheduling.dag import DagRun
from voice_agent.application.scheduling.events import CallEvent, RuntimeEvents
from voice_agent.domain.conversation.memory import Analysis, CallMemory, Message, Snapshot
from voice_agent.domain.scheduling.plan import EventKind, Plan

logger = logging.getLogger(__name__)


class _TurnResults:
    """播报完成前暂存结果，正常结束后允许后台分析补交。"""

    def __init__(self, snapshot: Snapshot, memory: CallMemory) -> None:
        self.snapshot = snapshot
        self._memory = memory
        self._staged: list[Analysis] = []
        self.finished = False
        self._interrupted = False

    def claim(self, name: str) -> None:
        if name == "needs":
            self._memory.claim(self.snapshot)

    def receive(self, name: str, result: Analysis | None) -> None:
        if self._interrupted:
            return
        if result is None:
            if name == "needs":
                self._memory.settle(self.snapshot, committed=False)
        elif self.finished:
            self._memory.commit(self.snapshot, result)
        else:
            self._staged.append(result)

    def finish(self, interrupted: bool) -> None:
        self.finished = True
        self._interrupted = interrupted
        if interrupted:
            self._memory.settle(self.snapshot, committed=False)
        else:
            for result in self._staged:
                self._memory.commit(self.snapshot, result)
        self._staged.clear()


class Reply:
    """一次有效发言至对应播报结束。直接回复也必须通知播报结果。"""

    def __init__(self, plan: Plan, results: _TurnResults, run: DagRun) -> None:
        self.snapshot = results.snapshot
        self._plan = plan
        self._results = results
        self._run = run
        self._requested = False

    def _available(self, name: str) -> bool:
        if name in self._run:
            return True
        rule = self._plan.rules.get(name)
        return bool(rule and rule.on_demand and all(
            self._available(parent) for parent in rule.depends_on
        ))

    @property
    def tools(self) -> tuple[str, ...]:
        """只有可按需调用且本轮能满足前置条件的能力才对模型开放。"""
        return tuple(name for name in self._plan.tools if self._available(name))

    async def request(self, names: Sequence[str]) -> list[Analysis | None]:
        """按调用顺序对应工具结果，重复工具共享同一任务。None 表示分析不可用。"""
        if self._results.finished:
            raise asyncio.CancelledError
        if self._requested:
            raise ValueError("Only one tool batch is allowed per reply")
        self._requested = True
        allowed = self.tools
        selected = [name for name in dict.fromkeys(names) if name in allowed]
        for name in selected:
            self._run.submit(name)
        results = await asyncio.gather(*(self._run.wait(name) for name in selected))
        if self._results.finished:
            raise asyncio.CancelledError
        by_name = dict(zip(selected, results, strict=True))
        return [by_name.get(name) for name in names]

    def _finish(self, *, interrupted: bool) -> None:
        self._results.finish(interrupted)
        if interrupted:
            self._run.cancel()


class CallScheduler:
    def __init__(
        self,
        call_id: str,
        plan: Plan,
        analyze: Analyzer,
        *,
        events: RuntimeEvents | None = None,
        listeners: Mapping[str, Callable[[CallEvent], None]] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._call_id = call_id
        self._plan = plan
        self._analyze = analyze
        self._clock = clock
        self._listeners = dict(listeners or {})
        self._events = events or RuntimeEvents(call_id)
        self._started: float | None = None
        self._sequence = 0
        self._seen: set[str] = set()
        self._memory = CallMemory()
        self._replies: dict[str, Reply] = {}
        self._runs: set[DagRun] = set()
        self._retiring: set[asyncio.Task] = set()
        self._ticks: dict[int, int] = {}
        self._busy: dict[str, asyncio.Task] = {}
        self._timer: asyncio.Task | None = None
        self._closing: asyncio.Task | None = None

    @property
    def tools(self) -> tuple[str, ...]:
        return self._plan.tools

    @property
    def closing(self) -> bool:
        return self._closing is not None

    def _elapsed(self) -> float:
        return 0 if self._started is None else self._clock() - self._started

    def _publish(self, kind: EventKind, period: int = 0) -> None:
        self._sequence += 1
        event = CallEvent(
            self._call_id, self._sequence, kind, len(self._seen), int(self._elapsed() * 1000),
            period,
        )
        for key, listener in self._listeners.items():
            try:
                listener(event)
            except Exception as exc:
                logger.warning("[Schedule] listener=%s error=%s", key, type(exc).__name__)

    def connect(self) -> None:
        if self._closing or self._started is not None:
            return
        self._started = self._clock()
        self._dispatch(EventKind.CONNECTED)
        self._ticks = dict.fromkeys(self._plan.periods, 0)
        if self._ticks:
            self._timer = asyncio.create_task(self._tick())

    def begin(
        self, message_id: str, text: str, history: tuple[Message, ...] = ()
    ) -> Reply | None:
        if self._closing or not message_id or message_id in self._seen or not text.strip():
            return None
        self.connect()
        self._seen.add(message_id)
        turn = len(self._seen)
        snapshot = self._memory.snapshot(turn, Message(message_id, "user", text), history)
        self._publish(EventKind.USER_TURN)
        results = _TurnResults(snapshot, self._memory)
        run = DagRun(
            self._sequence, snapshot, self._plan, self._analyze, self._events,
            results.receive, on_submit=results.claim,
        )
        reply = Reply(self._plan, results, run)
        self._runs.add(run)
        self._replies[message_id] = reply
        for name in self._plan.select(EventKind.USER_TURN):
            run.submit(name)
        rounded = self._plan.select(EventKind.ROUND, turn=turn)
        if rounded:
            self._publish(EventKind.ROUND)
            for name in rounded:
                run.submit(name)
        run.prefetch()
        return reply

    def finish(self, message_id: str, *, interrupted: bool) -> None:
        reply = self._replies.pop(message_id, None)
        if reply is not None:
            reply._finish(interrupted=interrupted)
            self._retire(reply._run)

    def interrupted(self, speech_id: str, turn: int) -> None:
        if not self._closing:
            self._events.interrupted(speech_id, turn)

    def _retire(self, run: DagRun) -> None:
        async def release() -> None:
            await run.join()
            self._runs.discard(run)

        task = asyncio.create_task(release())
        self._retiring.add(task)
        task.add_done_callback(self._retiring.discard)

    def _dispatch(self, kind: EventKind, period: int = 0) -> None:
        self._publish(kind, period)
        names = self._plan.select(kind, period=period)
        if not names:
            return
        snapshot = self._memory.snapshot(len(self._seen))

        def receive(name: str, result: Analysis | None) -> None:
            if result is not None and not self._closing:
                self._memory.commit(snapshot, result)

        run = DagRun(self._sequence, snapshot, self._plan, self._analyze, self._events, receive)
        self._runs.add(run)
        # 先固定上一周期尚未结束的任务，避免同一周期内误判依赖正忙。
        busy = {key for key, task in self._busy.items() if not task.done()}

        def ready(name: str) -> bool:
            return name not in busy and all(ready(p) for p in self._plan.rules[name].depends_on)

        for name in names:
            if kind == EventKind.TIMER:
                if ready(name):
                    self._busy[name] = run.submit(name)
            else:
                run.submit(name)
        self._retire(run)

    def poll_timers(self) -> None:
        if self._closing:
            return
        elapsed = self._elapsed()
        for period, last in self._ticks.items():
            tick = int(elapsed // period)
            if tick > last:
                self._ticks[period] = tick
                self._dispatch(EventKind.TIMER, period)

    async def _tick(self) -> None:
        while not self._closing:
            deadline = min(period * (tick + 1) for period, tick in self._ticks.items())
            await asyncio.sleep(max(0, deadline - self._elapsed()))
            self.poll_timers()

    def close(self) -> asyncio.Task:
        """同步拒绝迟到回调，多个终止信号共享一个回收任务。"""
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
            if self._timer:
                self._timer.cancel()
            for reply in self._replies.values():
                reply._finish(interrupted=True)
            for run in self._runs:
                run.cancel()
        return self._closing

    async def _shutdown(self) -> None:
        try:
            if self._timer:
                await asyncio.gather(self._timer, return_exceptions=True)
            await asyncio.gather(*(run.join() for run in self._runs))
            self._runs.clear()
            if self._started is not None:
                self._dispatch(EventKind.HANGUP)
            await asyncio.gather(*self._retiring)
        finally:
            await self._events.close()
            self._replies.clear()
            self._listeners.clear()
            self._busy.clear()
            self._seen.clear()
            self._memory = CallMemory()
