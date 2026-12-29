"""同一通电话的所有 DAG 在一个事件循环内分配执行名额。"""

import asyncio
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from voice_agent.domain.scheduling.plan import ExecutionPolicy, Plan


class TaskState(StrEnum):
    WAITING = "waiting"  # 等待前置
    QUEUED = "queued"
    GRANTED = "granted"  # 已唤醒，协程尚未恢复
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    CACHED = "cached"
    FAILED = "failed"
    SKIPPED = "skipped"
    REJECTED = "rejected"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


@dataclass(eq=False, slots=True)
class Execution:
    sequence: int
    name: str
    state: TaskState = TaskState.WAITING
    reason: str | None = None
    started_at: float | None = None
    ended_at: float | None = None
    replaced: bool = False
    entered_queue: bool = False

    @property
    def task_id(self) -> str:
        return f"{self.sequence}/{self.name}"

    @property
    def rejected(self) -> bool:
        return self.state == TaskState.REJECTED or self.reason == "dependency_rejected"

    @property
    def elapsed_ms(self) -> int | None:
        if self.started_at is None or self.ended_at is None:
            return None
        return int((self.ended_at - self.started_at) * 1000)


class ExecutionPool:
    """不创建后台消费者。交还名额时直接为可运行的等待者预留两级名额。"""

    def __init__(self, plan: Plan, clock: Callable[[], float] = time.monotonic) -> None:
        self._plan = plan
        self.clock = clock
        self._limit = plan.policy.max_concurrent_tasks
        self._active: Counter[str] = Counter()
        self._running = 0
        self.peak_concurrency = 0
        self._serial: dict[str, dict[Execution, None]] = defaultdict(dict)
        self._latest: dict[str, int] = {}
        self._supersede: dict[str, Callable[[], None]] = {}
        self._queue: dict[Execution, asyncio.Future[None]] = {}

    def advance(self, sequence: int, name: str) -> None:
        """在新输入认领原话前，使上一任务失去提交资格。"""
        if self._plan.rules[name].execution_policy != ExecutionPolicy.LATEST:
            return
        if sequence > self._latest.get(name, -1):
            self._latest[name] = sequence
            previous = self._supersede.pop(name, None)
            if previous is not None:
                previous()

    def register(self, sequence: int, name: str, supersede: Callable[[], None]) -> Execution:
        job = Execution(sequence, name)
        policy = self._plan.rules[name].execution_policy
        if policy == ExecutionPolicy.LATEST:
            self.advance(sequence, name)
            if self._latest[name] == sequence:
                self._supersede[name] = supersede
            else:
                job.replaced = True
        elif policy == ExecutionPolicy.SERIAL:
            # 前置可能乱序完成，只有最早提交且尚未退出的节点能执行。
            self._serial[name][job] = None
        return job

    def _blocked(self, job: Execution) -> str | None:
        rule = self._plan.rules[job.name]
        if rule.execution_policy == ExecutionPolicy.SERIAL:
            if next(iter(self._serial[job.name])) is not job:
                return "serial_order"
        if self._active.total() >= self._limit:
            return "call_limit"
        if rule.max_concurrency is not None and self._active[job.name] >= rule.max_concurrency:
            return "role_limit"
        return None

    async def acquire(self, job: Execution) -> bool:
        """未获准的节点已有明确终态。排队取消和已唤醒后的取消均由调用方收尾。"""
        rule = self._plan.rules[job.name]
        policy = rule.execution_policy
        blocked = self._blocked(job)
        if not blocked:
            self._active[job.name] += 1
        else:
            if policy == ExecutionPolicy.PARALLEL:
                self.finish(job, TaskState.REJECTED, blocked)
                return False
            if policy == ExecutionPolicy.SERIAL:
                queued = sum(other.name == job.name for other in self._queue)
                if queued >= (rule.max_queue_size or self._limit):
                    self.finish(job, TaskState.REJECTED, "queue_full")
                    return False
            job.state = TaskState.QUEUED
            job.entered_queue = True
            ready = asyncio.get_running_loop().create_future()
            self._queue[job] = ready
            await ready
            if job.state != TaskState.GRANTED:
                return False
        job.state = TaskState.RUNNING
        job.started_at = self.clock()
        self._running += 1
        self.peak_concurrency = max(self.peak_concurrency, self._running)
        return True

    def finish(self, job: Execution, state: TaskState, reason: str | None = None) -> None:
        if job.ended_at is not None:
            return
        running = job.state == TaskState.RUNNING
        if job.state == TaskState.GRANTED:
            self._active[job.name] -= 1
        job.state = state
        job.reason = reason
        job.ended_at = self.clock()
        if self._latest.get(job.name) == job.sequence:
            self._supersede.pop(job.name, None)
        if not running:
            self._remove(job)

    def release(self, job: Execution) -> None:
        """实际执行退出后才归还名额，包括已失效但仍在清理的请求。"""
        self._running -= 1
        self._active[job.name] -= 1
        self._remove(job)

    def _remove(self, job: Execution) -> None:
        if job.name in self._serial:
            self._serial[job.name].pop(job, None)
        waiter = self._queue.pop(job, None)
        if waiter is not None and not waiter.done():
            waiter.set_result(None)
        self._wake()

    def _wake(self) -> None:
        for job, waiter in tuple(self._queue.items()):
            if self._active.total() >= self._limit:
                break
            if waiter.done() or self._blocked(job):
                continue
            del self._queue[job]
            self._active[job.name] += 1
            job.state = TaskState.GRANTED
            waiter.set_result(None)
