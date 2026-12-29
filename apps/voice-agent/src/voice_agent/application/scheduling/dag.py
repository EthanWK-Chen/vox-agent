"""一个事件实例使用一份固定输入，发言、定轮和工具调用共享同一实例。"""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from types import MappingProxyType

from voice_agent.application.ports.analysis import Analyzer
from voice_agent.application.scheduling.cache import AnalysisCache
from voice_agent.application.scheduling.context import CacheKey
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.execution import Execution, ExecutionPool, TaskState
from voice_agent.application.scheduling.metrics import ScheduleMetrics
from voice_agent.domain.conversation.memory import Analysis, Snapshot
from voice_agent.domain.scheduling.batch import TargetState
from voice_agent.domain.scheduling.plan import Plan


@dataclass(slots=True)
class _Node:
    job: Execution
    snapshot: Snapshot
    output: asyncio.Future[Analysis | None]
    # 替换时可立即解除工具等待，仍有后继的旧节点继续按原快照交付。
    dependency: asyncio.Future[Analysis | None]
    runner: asyncio.Task[None] | None = None
    timer: asyncio.TimerHandle | None = None
    waiters: int = 0
    pending_key: CacheKey | None = None
    output_at: float | None = None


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
        on_submit: Callable[[str], Snapshot | None] | None = None,
        pool: ExecutionPool | None = None,
        cache: AnalysisCache | None = None,
        metrics: ScheduleMetrics | None = None,
    ) -> None:
        self.snapshot = snapshot
        self.metrics = metrics or ScheduleMetrics()
        self._sequence = sequence
        self._plan = plan
        self._analyze = analyze
        self._events = events
        self._on_result = on_result
        self._on_submit = on_submit
        self._pool = pool or ExecutionPool(plan)
        self._cache = cache
        self._played = False
        self._nodes: dict[str, _Node] = {}
        self._roots: set[str] = set()
        self._unclaimed: set[str] = set()
        self._cancelled: str | None = None

    def __contains__(self, name: str) -> bool:
        return name in self._nodes

    def execution(self, name: str) -> Execution:
        return self._nodes[name].job

    def target_state(
        self, name: str, deadline: float, pending: set[asyncio.Future[Analysis | None]],
    ) -> TargetState:
        """按完成时刻取状态，同时监听必要前置，避免等待拒绝信号逐层传播。"""
        node = self._nodes[name]
        if node.output_at is not None and node.output_at <= deadline:
            if node.job.replaced:
                return TargetState.UNAVAILABLE
            if node.job.rejected:
                return TargetState.REJECTED
            if node.output.result() is not None:
                return TargetState.SUCCESS
            return TargetState.UNAVAILABLE

        def rejected(parent: str) -> bool:
            item = self._nodes[parent]
            if item.job.ended_at is not None and item.job.ended_at <= deadline:
                return item.job.rejected
            if not item.dependency.done():
                pending.add(item.dependency)
            return any(rejected(key) for key in self._plan.rules[parent].depends_on)

        if any(rejected(key) for key in self._plan.rules[name].depends_on):
            return TargetState.REJECTED
        if not node.output.done():
            pending.add(node.output)
        return TargetState.PENDING

    def prefetch(self) -> None:
        if self._cancelled:
            raise asyncio.CancelledError
        for name, rule in self._plan.rules.items():
            if rule.prefetch and name not in self:
                self._unclaimed.add(name)
                self._roots.add(name)
                self._require(name, prefetch=True)

    def submit(self, name: str) -> asyncio.Future[Analysis | None]:
        """同一轮每个节点只登记一次，失败、拒绝和超时均不重试。"""
        if self._cancelled:
            raise asyncio.CancelledError
        self._roots.add(name)
        return self._require(name).output

    def _require(self, name: str, *, prefetch: bool = False) -> _Node:
        if name in self._nodes:
            node = self._nodes[name]
            if name in self._unclaimed and not prefetch:
                self._unclaimed.remove(name)
                if not node.job.replaced:
                    self._claim(node)
                    if node.output.done():
                        self._accept(node, node.output.result())
            return node

        rule = self._plan.rules[name]
        parents = {key: self._require(key) for key in rule.depends_on}
        job = self._pool.register(self._sequence, name, lambda: self._replace(name))
        loop = asyncio.get_running_loop()
        node = _Node(job, self.snapshot, loop.create_future(), loop.create_future())
        self._nodes[name] = node
        if job.replaced:
            self._stop(node, "replaced")
            return node
        if not prefetch:
            self._claim(node)
        inputs = {
            key: parent.output if parent.job.replaced else parent.dependency
            for key, parent in parents.items()
        }
        node.runner = loop.create_task(self._execute(node, inputs))
        return node

    def _claim(self, node: _Node) -> None:
        if self._on_submit:
            node.snapshot = self._on_submit(node.job.name) or self.snapshot

    async def wait(self, name: str) -> Analysis | None:
        node = self._nodes[name]
        node.waiters += 1
        try:
            result = await asyncio.shield(node.output)
            if self._cancelled:
                raise asyncio.CancelledError
            return result
        finally:
            node.waiters -= 1
            if not node.waiters and name not in self._roots and not node.output.done():
                self._prune()

    def _replace(self, name: str) -> None:
        node = self._nodes[name]
        node.job.replaced = True
        self._roots.discard(name)
        node.output_at = self._pool.clock()
        node.output.set_result(None)
        if name not in self._unclaimed:
            self._on_result(name, None)
        self._prune()

    def release_turn(self, adopted: set[str] | None = None) -> None:
        """批次退出后只保留已采用的通话级任务和它们仍需的前置。"""
        self._roots.clear()
        self._prune(adopted=adopted or set())

    def confirm_playback(self) -> None:
        """先丢弃未采用的提前任务，再开放本轮缓存写入。"""
        if self._unclaimed:
            self._roots.difference_update(self._unclaimed)
            self._prune()
        self._played = True
        for node in self._nodes.values():
            if node.output.done():
                self._store(node)

    def _store(self, node: _Node) -> None:
        key = node.pending_key
        node.pending_key = None
        job = node.job
        if key is None or self._cache is None or self._cancelled or job.replaced:
            return
        if job.state != TaskState.SUCCEEDED or job.name in self._unclaimed:
            return
        result = node.output.result()
        if result is not None:
            self._cache.store(key, result, node.snapshot.turn, job.task_id)

    def _prune(self, *, adopted: set[str] | None = None) -> None:
        keep = set()

        def retain(name: str) -> None:
            if name in keep:
                return
            job = self._nodes[name].job
            if job.ended_at is not None and (
                adopted is None or job.state not in (TaskState.SUCCEEDED, TaskState.CACHED)
            ):
                return
            keep.add(name)
            for parent in self._plan.rules[name].depends_on:
                retain(parent)

        if adopted is not None:
            # 批次结算时还要追溯已完成的前置，保留实际采用结果的缓存资格。
            for name in adopted:
                retain(name)
        for name, node in self._nodes.items():
            background = self._plan.rules[name].result_scope == "call" and name not in self._unclaimed
            if not node.job.replaced and (name in self._roots or node.waiters or background):
                retain(name)
        for name, node in self._nodes.items():
            if name in keep:
                continue
            if adopted is not None:
                node.pending_key = None
            if node.job.ended_at is None:
                self._stop(node, "replaced" if node.job.replaced else "unused")

    def _accept(self, node: _Node, result: Analysis | None) -> None:
        # 已完成的提前任务在认领时交付，其他任务在完成时交付。两条路径互斥。
        if node.job.state == TaskState.CACHED and result is not None:
            self.metrics.saved_sub_requests += 1
        self._on_result(node.job.name, result)

    def _deliver(self, node: _Node, result: Analysis | None) -> None:
        self.metrics.finish(node.job)
        if node.timer is not None:
            node.timer.cancel()
            node.timer = None
        node.dependency.set_result(result)
        if not node.output.done():
            node.output_at = node.job.ended_at
            node.output.set_result(result)
            name = node.job.name
            if not self._cancelled and name not in self._unclaimed:
                self._accept(node, result)
                if self._played:
                    self._store(node)

    def _publish(self, node: _Node, kind: str, **details) -> None:
        job = node.job
        self._events.publish(
            kind, self.snapshot.turn, job.task_id, agent=job.name,
            elapsed_ms=job.elapsed_ms, **details,
        )

    def _stop(self, node: _Node, reason: str) -> None:
        job = node.job
        if job.ended_at is not None:
            return
        timeout = reason == "execution_timeout"
        self._pool.finish(job, TaskState.TIMED_OUT if timeout else TaskState.CANCELLED, reason)
        if timeout:
            self._publish(
                node, "agent_execution_timeout", limit_ms=self._plan.execution_timeout_ms(job.name),
            )
        else:
            self._publish(node, "agent_cancelled", reason=reason)
        self._deliver(node, None)
        if node.runner is not None and node.runner is not asyncio.current_task():
            node.runner.cancel()

    def _expire(self, node: _Node, deadline: float) -> None:
        if node.job.ended_at is not None:
            return
        remaining = deadline - self._pool.clock()
        if remaining > 0:
            node.timer = asyncio.get_running_loop().call_later(remaining, self._expire, node, deadline)
            return
        self._stop(node, "execution_timeout")
        self._prune()

    async def _execute(
        self, node: _Node, parents: dict[str, asyncio.Future[Analysis | None]]
    ) -> None:
        job = node.job
        try:
            result = await self._run_node(node, parents)
            if not node.dependency.done():
                self._deliver(node, result)
        finally:
            if job.ended_at is None:
                self._stop(node, self._cancelled or "cancelled")
            if job.started_at is not None:
                self._pool.release(job)
            if parents and not self._cancelled:
                self._prune()

    async def _run_node(
        self, node: _Node, parents: dict[str, asyncio.Future[Analysis | None]]
    ) -> Analysis | None:
        job = node.job
        pending = set(parents.values())
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            failed = [
                self.execution(key) for key, task in parents.items()
                if task in done and task.result() is None
            ]
            if failed:
                rejected = any(p.rejected for p in failed)
                reason = "dependency_rejected" if rejected else "dependency_failed"
                self._pool.finish(job, TaskState.SKIPPED, reason)
                return None
        dependencies = {
            key: value for key, task in parents.items() if (value := task.result()) is not None
        }
        if self._cache is not None:
            node.pending_key, cached = self._cache.lookup(
                job.name, node.snapshot, dependencies, job.task_id,
            )
            if cached is not None:
                self._pool.finish(job, TaskState.CACHED)
                return cached
        if not await self._pool.acquire(job):
            self._publish(node, "agent_rejected", reason=job.reason)
            return None
        limit = self._plan.execution_timeout_ms(job.name) / 1000
        assert job.started_at is not None
        deadline = job.started_at + limit
        node.timer = asyncio.get_running_loop().call_later(limit, self._expire, node, deadline)
        self._publish(node, "agent_started")
        usage = self.metrics.sub_request()
        try:
            result = await self._analyze(job.name, node.snapshot, MappingProxyType(dependencies))
            usage.input_tokens = result.input_tokens
            usage.output_tokens = result.output_tokens
            if job.ended_at is not None:
                return None
            result.validate(job.name, node.snapshot)
        except Exception as exc:
            if job.ended_at is None:
                if self._pool.clock() >= deadline:
                    self._stop(node, "execution_timeout")
                else:
                    self._pool.finish(job, TaskState.FAILED, type(exc).__name__)
                    self._publish(node, "agent_failed", error=type(exc).__name__)
            return None
        if self._pool.clock() >= deadline:
            self._stop(node, "execution_timeout")
            return None
        self._pool.finish(job, TaskState.SUCCEEDED)
        self._publish(
            node, "agent_completed", input_tokens=result.input_tokens, output_tokens=result.output_tokens,
        )
        return result.analysis

    def cancel(self, reason: str = "interrupted") -> None:
        if self._cancelled and (reason != "hangup" or self._cancelled == "hangup"):
            return
        self._cancelled = reason
        for node in self._nodes.values():
            node.pending_key = None
            if node.job.ended_at is None:
                self._stop(node, reason)
            elif node.runner is not None and not node.runner.done():
                # 早已失效的执行可能仍在清理，挂断时再次传递取消。
                node.runner.cancel()

    async def join(self, *, cancel_after: float | None = None) -> None:
        runners = [node.runner for node in self._nodes.values() if node.runner is not None]
        if runners and cancel_after is not None:
            # 已结算的协程可能在首次取消后仍等待 I/O。只重发信号，不重复结算。
            _, pending = await asyncio.wait(runners, timeout=cancel_after)
            for task in pending:
                task.cancel()
        await asyncio.gather(*(asyncio.shield(task) for task in runners), return_exceptions=True)
