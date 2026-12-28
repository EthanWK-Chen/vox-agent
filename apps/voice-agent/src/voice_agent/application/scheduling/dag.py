"""一个事件实例使用一份固定输入，发言、定轮和工具调用共享同一实例。"""

import asyncio
import time
from collections.abc import Callable
from types import MappingProxyType

from voice_agent.application.ports.analysis import Analyzer
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.domain.conversation.memory import Analysis, Snapshot
from voice_agent.domain.scheduling.plan import Plan


class DagRun:
    def __init__(
        self,
        sequence: int,
        snapshot: Snapshot,
        plan: Plan,
        analyze: Analyzer,
        events: RuntimeEvents,
        on_result: Callable[[str, Analysis | None], None],
        *,
        on_submit: Callable[[str], None] | None = None,
    ) -> None:
        self.snapshot = snapshot
        self._sequence = sequence
        self._plan = plan
        self._analyze = analyze
        self._events = events
        self._on_result = on_result
        self._on_submit = on_submit
        self._tasks: dict[str, asyncio.Task[Analysis | None]] = {}
        self._unclaimed: set[str] = set()
        self._cancelled = False

    def __contains__(self, name: str) -> bool:
        return name in self._tasks

    def prefetch(self) -> None:
        # 自动任务和已经提交的前置任务始终按正常路径交付。
        if self._cancelled:
            raise asyncio.CancelledError
        for name, rule in self._plan.rules.items():
            if not rule.prefetch or name in self._tasks:
                continue
            self._unclaimed.add(name)
            self._tasks[name] = asyncio.create_task(self._execute(name, {}))

    def submit(self, name: str) -> asyncio.Task[Analysis | None]:
        """同一实例内快照和每个直接前置的结果固定，按节点复用成功、失败及在途任务。"""
        if self._cancelled:
            raise asyncio.CancelledError
        if name in self._unclaimed:
            self._unclaimed.remove(name)
            if self._on_submit is not None:
                self._on_submit(name)
            task = self._tasks[name]
            if task.done():
                self._on_result(name, task.result())
        if name not in self._tasks:
            parents = {key: self.submit(key) for key in self._plan.rules[name].depends_on}
            if self._on_submit is not None:
                self._on_submit(name)
            self._tasks[name] = asyncio.create_task(self._execute(name, parents))
        return self._tasks[name]

    async def wait(self, name: str) -> Analysis | None:
        result = await asyncio.shield(self._tasks[name])
        if self._cancelled:
            raise asyncio.CancelledError
        return result

    async def _execute(
        self, name: str, parents: dict[str, asyncio.Task[Analysis | None]]
    ) -> Analysis | None:
        # 任一前置失败即可跳过本节点，无需按配置顺序等待慢任务。
        pending = set(parents.values())
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            if self._cancelled:
                raise asyncio.CancelledError
            if any(task.result() is None for task in done):
                self._on_result(name, None)
                return None
        dependencies = {
            key: value for key, task in parents.items() if (value := task.result()) is not None
        }

        task_id = f"{self._sequence}/{name}"
        turn = self.snapshot.turn
        started = time.monotonic()
        self._events.publish("agent_started", turn, task_id, agent=name)
        try:
            result = await self._analyze(name, self.snapshot, MappingProxyType(dependencies))
            result.validate(name, self.snapshot)
        except Exception as exc:
            if self._cancelled:
                raise asyncio.CancelledError from None
            self._events.publish(
                "agent_failed", turn, task_id, agent=name,
                elapsed_ms=int((time.monotonic() - started) * 1000), error=type(exc).__name__,
            )
            if name not in self._unclaimed:
                self._on_result(name, None)
            return None
        if self._cancelled:
            raise asyncio.CancelledError
        self._events.publish(
            "agent_completed", turn, task_id, agent=name,
            elapsed_ms=int((time.monotonic() - started) * 1000),
            input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        )
        if name not in self._unclaimed:
            self._on_result(name, result.analysis)
        return result.analysis

    def cancel(self) -> None:
        self._cancelled = True
        for task in self._tasks.values():
            task.cancel()

    async def join(self) -> None:
        await asyncio.gather(*self._tasks.values(), return_exceptions=True)
