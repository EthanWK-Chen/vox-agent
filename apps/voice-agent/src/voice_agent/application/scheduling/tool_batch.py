"""一轮工具请求共用一个单调时钟截止时间，结算不等待底层请求退出。"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from voice_agent.application.scheduling.dag import DagRun
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.domain.conversation.memory import Analysis
from voice_agent.domain.scheduling.batch import BatchDecision, Target, TargetState, settle
from voice_agent.domain.scheduling.plan import Plan


Pending = set[asyncio.Future[Analysis | None]]
WaitFirst = Callable[[Pending, float], Awaitable[None]]


async def wait_first(pending: Pending, remaining: float) -> None:
    # asyncio.wait 不会在超时或当前等待者退出时取消共享 Future。
    await asyncio.wait(pending, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)


@dataclass(frozen=True, slots=True)
class BatchResult:
    batch_id: str
    limit_ms: int
    elapsed_ms: float
    decision: BatchDecision

    def publish(self, events: RuntimeEvents, run: DagRun) -> None:
        turn = run.snapshot.turn
        for target in self.decision.targets:
            if target.state != TargetState.TIMEOUT:
                continue
            job = run.execution(target.name)
            if job.reason == "unused":
                action = "cancelled"
            elif job.ended_at is None:
                action = "background"
            else:
                action = "late"
            events.publish(
                "agent_timeout", turn, job.task_id, agent=target.name, required=target.required,
                batch_id=self.batch_id, elapsed_ms=round(self.elapsed_ms),
                limit_ms=self.limit_ms, reason=action,
            )
        if self.decision.fallback_reason is not None:
            events.publish(
                "agent_fallback", turn, self.batch_id, batch_id=self.batch_id,
                elapsed_ms=round(self.elapsed_ms), limit_ms=self.limit_ms,
                reason=self.decision.fallback_reason.value,
            )


async def wait_for_batch(
    run: DagRun, plan: Plan, names: tuple[str, ...], started: float,
    clock: Callable[[], float], wait: WaitFirst,
) -> tuple[BatchResult, dict[str, Analysis | None]]:
    """只接收已授权、去重且非空的目标。首次决策和后续回复不计入预算。"""
    limit = plan.policy.wait_timeout_ms
    deadline = started + limit / 1000
    outputs = {name: run.submit(name) for name in names}
    while True:
        pending: Pending = set()
        targets = tuple(
            Target(name, plan.rules[name].required, run.target_state(name, deadline, pending))
            for name in names
        )
        now = clock()
        decision = settle(targets, expired=now >= deadline)
        if decision is not None:
            break
        await wait(pending, deadline - now)

    batch = BatchResult(f"batch/{run.snapshot.turn}", limit, (now - started) * 1000, decision)
    results = {
        target.name: outputs[target.name].result() if target.state == TargetState.SUCCESS else None
        for target in decision.targets
    }
    return batch, results
