"""每通电话独占事件序号、轮次、计时器和分析任务。"""

import asyncio
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from functools import cached_property

from voice_agent.application.ports.analysis import Analyzer
from voice_agent.application.scheduling.cache import AnalysisCache
from voice_agent.application.scheduling.dag import DagRun
from voice_agent.application.scheduling.events import CallEvent, OrderDecision, RuntimeEvents
from voice_agent.application.scheduling.execution import ExecutionPool
from voice_agent.application.scheduling.metrics import ScheduleMetrics, TokenUsage
from voice_agent.application.scheduling.orders import OrderExecution, OrderQueries, OrderWait
from voice_agent.application.scheduling.tool_batch import (
    BatchResult, WaitFirst, wait_first, wait_for_batch,
)
from voice_agent.domain.conversation.memory import Analysis, CallMemory, Message, Snapshot
from voice_agent.domain.conversation.order import (
    CLARIFY, NOT_QUERIED, confirmed_order, requests_demo_status,
)
from voice_agent.domain.scheduling.plan import EventKind, ExecutionPolicy, Plan

logger = logging.getLogger(__name__)
_HANGUP_GRACE_SECONDS = 0.2


class _TurnResults:
    """播报完成前暂存结果，正常结束后允许后台分析补交。"""

    def __init__(self, snapshot: Snapshot, memory: CallMemory, plan: Plan) -> None:
        self.snapshot = snapshot
        self._memory = memory
        self._plan = plan
        self._needs_snapshot = snapshot
        self._staged: list[tuple[Snapshot, Analysis]] = []
        self.finished = False
        self._interrupted = False

    def claim(self, name: str) -> Snapshot:
        if name == "needs":
            self._needs_snapshot = self._memory.claim(
                self.snapshot, recover=self._plan.rules[name].execution_policy == ExecutionPolicy.LATEST,
            )
            return self._needs_snapshot
        return self.snapshot

    def receive(self, name: str, result: Analysis | None) -> None:
        if self._interrupted:
            return
        snapshot = self._needs_snapshot if name == "needs" else self.snapshot
        if result is None:
            if name == "needs":
                self._memory.settle(snapshot, committed=False)
        elif self.finished:
            self._memory.commit(snapshot, result)
        else:
            self._staged.append((snapshot, result))

    def finish(self, interrupted: bool) -> None:
        self.finished = True
        self._interrupted = interrupted
        if interrupted:
            self._memory.settle(self._needs_snapshot, committed=False)
        else:
            for snapshot, result in self._staged:
                self._memory.commit(snapshot, result)
        self._staged.clear()


class Reply:
    """一次有效发言至对应播报结束。直接回复也必须通知播报结果。"""

    def __init__(
        self, plan: Plan, results: _TurnResults, run: DagRun, events: RuntimeEvents,
        clock: Callable[[], float], wait: WaitFirst, orders: OrderQueries | None,
    ) -> None:
        self.snapshot = results.snapshot
        self._plan = plan
        self._results = results
        self._run = run
        self._events = events
        self._clock = clock
        self._wait = wait
        self._batch: BatchResult | None = None
        self._requested = False
        self._orders = orders
        self._lookup: OrderWait | None = None
        self.order_rejection: str | None = None

    @property
    def batch(self) -> BatchResult | None:
        return self._batch

    @property
    def finished(self) -> bool:
        return self._results.finished

    def main_request(self) -> TokenUsage:
        """首次决策和续答各登记一次，只接收用量数值。"""
        return self._run.metrics.main_request()

    @property
    def backup_prompts(self) -> tuple[str, ...]:
        """只有已判定降级的批次才提供通用提示和触发角色的专属提示。"""
        if self._batch is None or self._batch.decision.fallback_reason is None:
            return ()
        prompts = [self._plan.policy.backup_prompt]
        for name in self._batch.decision.fallback_agents:
            prompt = self._plan.rules[name].backup_prompt
            if prompt:
                prompts.append(prompt)
        return tuple(prompts)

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

    def _claim_batch(self) -> None:
        if self.finished:
            raise asyncio.CancelledError
        if self._requested:
            raise ValueError("Only one tool batch is allowed per reply")
        self._requested = True

    @property
    def call_id(self) -> str:
        return self._events.call_id

    @property
    def orders_enabled(self) -> bool:
        return self._orders is not None

    @property
    def order_history(self) -> tuple[OrderExecution, ...]:
        return self._orders.history_before(self.snapshot.turn) if self._orders else ()

    @cached_property
    def _order_input(self) -> tuple[str | None, str]:
        """仅依据本轮固定快照提取单号和证据类型，校验和日志共用。"""
        text = self.snapshot.current.text
        history = self.snapshot.history
        following = bool(history and history[-1].role == "assistant"
                         and history[-1].text in (CLARIFY, NOT_QUERIED))
        number = confirmed_order(text, following_question=following)
        if requests_demo_status(text):
            return number, "explicit" if number else "unconfirmed"
        if number is None:
            return None, "none"
        if following and confirmed_order(text) is None:
            return number, "followup"
        return number, "labeled"

    @property
    def order_evidence(self) -> str:
        return self._order_input[1]

    def record_order_decision(self, decision: OrderDecision) -> None:
        if self.orders_enabled:
            turn = self.snapshot.turn
            self._events.publish("order_decision", turn, f"main-{turn}-{decision.phase}", decision=decision)

    def unverified_order_answer(self) -> str | None:
        if self._orders is None:
            return None
        number, evidence = self._order_input
        if number is not None:
            return NOT_QUERIED
        if evidence == "unconfirmed":
            return CLARIFY
        return None

    def lookup_order(self, ids: Sequence[str | None]) -> OrderWait | None:
        """只接受与客户原话一致的参数。重复调用共享一次查询。"""
        self._claim_batch()
        expected, _ = self._order_input
        if self._orders is None:
            return None
        if expected is None:
            self.order_rejection = "unconfirmed_order"
        elif not ids or any(
            not isinstance(i, str) or len(i) != 4 or not i.isascii() or not i.isdigit() for i in ids
        ):
            self.order_rejection = "invalid_arguments"
        elif any(i != expected for i in ids):
            self.order_rejection = "order_mismatch"
        if self.order_rejection:
            return None
        self._lookup = self._orders.submit(
            self.snapshot.turn, [expected], call_id=self.call_id, message_id=self.snapshot.current.id,
        )
        return self._lookup

    async def request(self, names: Sequence[str]) -> list[Analysis | None]:
        """按调用顺序对应工具结果，重复工具共享同一任务。None 表示分析不可用。"""
        self._claim_batch()
        started = self._clock()
        allowed = self.tools
        selected = tuple(name for name in dict.fromkeys(names) if name in allowed)
        if not selected:
            return [None] * len(names)
        self._run.metrics.submitted += 1
        by_name: dict[str, Analysis | None] = {}
        try:
            batch, by_name = await wait_for_batch(
                self._run, self._plan, selected, started, self._clock, self._wait,
            )
        finally:
            self._run.release_turn({name for name, value in by_name.items() if value is not None})
        if self.finished:
            raise asyncio.CancelledError
        self._batch = batch
        self._run.metrics.settle(batch.decision, batch.elapsed_ms)
        batch.publish(self._events, self._run)
        return [by_name.get(name) for name in names]

    def _finish(self, *, interrupted: bool) -> None:
        if self._lookup is not None:
            self._lookup.cancel()
        self._results.finish(interrupted)
        if interrupted:
            self._run.cancel()
        else:
            if not self._requested:
                self._run.metrics.direct_answers += 1
            self._run.confirm_playback()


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
        wait: WaitFirst = wait_first,
        orders: OrderQueries | None = None,
    ) -> None:
        self._call_id = call_id
        self._plan = plan
        self._analyze = analyze
        self._orders = orders
        self._clock = clock
        self._wait = wait
        self._pool = ExecutionPool(plan, clock)
        self._listeners = dict(listeners or {})
        self._events = events or RuntimeEvents(call_id)
        self._metrics = ScheduleMetrics()
        self._cache = AnalysisCache(plan, self._events, clock, metrics=self._metrics)
        self.summary: dict | None = None
        self._started: float | None = None
        self._sequence = 0
        self._seen: set[str] = set()
        self._memory = CallMemory()
        self._replies: dict[str, Reply] = {}
        self._runs: set[DagRun] = set()
        self._retiring: set[asyncio.Task] = set()
        self._ticks: dict[int, int] = {}
        self._busy: dict[str, asyncio.Future] = {}
        self._timer: asyncio.Task | None = None
        self._closing: asyncio.Task | None = None

    @property
    def tools(self) -> tuple[str, ...]:
        return self._plan.tools

    @property
    def closing(self) -> bool:
        return self._closing is not None

    @property
    def cache_size(self) -> int:
        return len(self._cache)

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
        automatic = self._plan.select(EventKind.USER_TURN)
        rounded = self._plan.select(EventKind.ROUND, turn=turn)
        for name in (*automatic, *rounded):
            self._pool.advance(self._sequence + 1, name)
        snapshot = self._memory.snapshot(turn, Message(message_id, "user", text), history)
        self._publish(EventKind.USER_TURN)
        results = _TurnResults(snapshot, self._memory, self._plan)
        run = DagRun(
            self._sequence, snapshot, self._plan, self._analyze, self._events,
            results.receive, on_submit=results.claim, pool=self._pool, cache=self._cache,
            metrics=self._metrics,
        )
        reply = Reply(self._plan, results, run, self._events, self._clock, self._wait, self._orders)
        self._runs.add(run)
        self._replies[message_id] = reply
        for name in automatic:
            run.submit(name)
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

        run = DagRun(
            self._sequence, snapshot, self._plan, self._analyze, self._events, receive,
            pool=self._pool, metrics=self._metrics,
        )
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

    async def wait_settled(self) -> None:
        """等待当前已登记的任务退出，供离线评测在首帧计时结束后收集用量。"""
        await asyncio.gather(*(run.join() for run in self._runs))

    def close(self) -> asyncio.Task:
        """同步拒绝迟到回调，多个终止信号共享一个回收任务。"""
        if self._closing is None:
            self._closing = asyncio.create_task(self._shutdown())
            self._cache.close()
            if self._timer:
                self._timer.cancel()
            for run in self._runs:
                run.cancel("hangup")
            for reply in self._replies.values():
                reply._finish(interrupted=True)
        return self._closing

    async def _shutdown(self) -> None:
        try:
            if self._timer:
                await asyncio.gather(self._timer, return_exceptions=True)
            if self._orders is not None:
                await self._orders.close()
            try:
                async with asyncio.timeout(2 * _HANGUP_GRACE_SECONDS):
                    await asyncio.gather(*(run.join(cancel_after=_HANGUP_GRACE_SECONDS) for run in self._runs))
            except TimeoutError:
                # 连接关闭才能唤醒的旧请求不能反过来阻止 Worker 关闭连接。
                # join 屏蔽了对执行协程的隐式取消，这里只结束旧轮的回收等待。
                logger.warning("[Schedule] cleanup_timeout runs=%d", len(self._runs))
                retiring = tuple(self._retiring)
                for task in retiring:
                    task.cancel()
                await asyncio.gather(*retiring, return_exceptions=True)
            self._runs.clear()
            if self._started is not None:
                self._dispatch(EventKind.HANGUP)
            await asyncio.gather(*self._retiring)
        finally:
            await self._events.close()
            turns = len(self._seen)
            self._replies.clear()
            self._listeners.clear()
            self._busy.clear()
            self._seen.clear()
            self._memory = CallMemory()
            try:
                self.summary = self._metrics.finalize(
                    self._call_id, turns, self._pool.peak_concurrency, self._events.dropped,
                )
            except Exception as exc:
                logger.warning("[Schedule] summary_error=%s", type(exc).__name__)
