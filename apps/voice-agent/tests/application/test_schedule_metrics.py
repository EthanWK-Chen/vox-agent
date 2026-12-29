"""通过实际批次和节点终态核对通话汇总，不依赖遥测订阅者。"""

import asyncio

import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.metrics import ScheduleMetrics
from voice_agent.domain.conversation.memory import CommunicationState, Intent
from voice_agent.domain.scheduling.plan import (
    CachePolicy, EventKind, ExecutionPolicy, Plan, Rule, SchedulePolicy, Trigger,
)


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    async def wait(self, pending, remaining):
        await asyncio.sleep(0)
        if not any(item.done() for item in pending):
            self.now += remaining


def tool(name, **kwargs):
    return Rule(name, on_demand=True, **kwargs)


def scheduler(analyze, *rules, clock=None, events=None, **policy):
    plan = Plan({rule.name: rule for rule in rules}, SchedulePolicy(**policy))
    options = {"clock": clock, "wait": clock.wait} if clock else {}
    return CallScheduler("call", plan, analyze, events=events, **options)


async def test_direct_and_invalid_requests_have_no_batch_or_execution_denominators():
    call = scheduler(None, tool("intent"))
    call.begin("a", "好")
    assert call.begin("a", "好") is None
    assert await call.begin("b", "你好").request(["unknown"]) == [None]
    assert call.summary is None
    await asyncio.gather(call.close(), call.close())
    summary = call.summary
    assert summary["turns"] == 2
    assert summary["batches"] == summary["unsettled_batches"] == summary["executions"] == 0
    assert summary["wait_ms"] == {"count": 0, "p50": None, "p95": None}
    for field in ("timeout_rate", "fallback_rate", "cancel_rate", "cache_hit_rate"):
        assert summary[field] is None
    await call.close()
    assert call.summary is summary


async def test_prefetch_reuse_cache_and_eviction_with_a_blocked_observer():
    clock = Clock()
    blocked = asyncio.Event()

    async def block(event):
        blocked.set()
        await asyncio.Future()

    async def analyze(name, snapshot, dependencies):
        clock.now += 0.125
        return Result(Intent(("私有结果",), False), 10, 2)

    events = RuntimeEvents("call", (block,), capacity=1)
    events.interrupted("opening", 0)
    rule = tool("intent", prefetch=True, cache=CachePolicy(True, ("utterance",), 1))
    call = scheduler(analyze, rule, events=events, clock=clock, max_entries=1)
    try:
        async with asyncio.timeout(2):
            await blocked.wait()
            for i, text in enumerate(["私有输入", "私有输入", "变化", "变化"]):
                if i == 3:
                    clock.now += 1
                reply = call.begin(str(i), text)
                await call.wait_settled()
                await reply.request(["intent", "intent"])
                call.finish(str(i), interrupted=False)
    finally:
        await call.close()
    summary = call.summary
    assert summary["dropped_events"] == events.dropped > 0
    assert summary["executions"] == summary["succeeded"] == summary["sub"]["requests"] == 3
    assert summary["sub"]["input_tokens"] == 30
    assert summary["sub"]["output_tokens"] == 6
    assert summary["batches"] == 4
    assert summary["wait_ms"]["p95"] == 0
    assert summary["cache_hits"] == 1 and summary["cache_misses"] == 3
    assert summary["saved_sub_requests"] == 1
    assert summary["cache_miss_expired"] == 1
    assert summary["cache_hit_rate"] == 0.25
    assert summary["cache_expired"] == summary["cache_lru_evicted"] == 1
    assert "私有" not in repr(summary)


async def test_cache_reasons_and_direct_answers_are_disjoint_and_redacted():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        return Result(Intent((), True))

    rule = tool("intent", cache=CachePolicy(True, ("utterance", "last_assistant_message")))
    call = scheduler(analyze, rule)
    try:
        for i, text in enumerate([
            "我要五百兆宽带", "我要500兆宽带。", "我要五百兆宽带", "就按之前的办",
            "私有直答", "私有打断", "私有无效工具",
        ]):
            reply = call.begin(str(i), text)
            if i < 4:
                assert await reply.request(["intent", "intent"]) == [Intent((), True)] * 2
            elif i == 6:
                assert await reply.request(["unknown"]) == [None]
            call.finish(str(i), interrupted=i == 5)
    finally:
        await call.close()
    summary = call.summary
    assert calls == [1, 4]
    assert summary["sub"]["requests"] == 2
    assert summary["cache_hit_exact"] == summary["cache_hit_normalized"] == 1
    assert summary["cache_hits"] == summary["saved_sub_requests"] == 2
    assert summary["cache_misses"] == summary["cache_miss_cold"] == 1
    assert summary["cache_bypassed"] == summary["direct_answers"] == 1
    assert summary["cache_hit_rate"] == 2 / 3
    assert "宽带" not in repr(summary) and "私有" not in repr(summary)


async def test_unclaimed_prefetch_hit_is_not_counted_as_an_adopted_result():
    async def analyze(name, snapshot, dependencies):
        return Result(Intent((), True))

    rule = tool("intent", prefetch=True, cache=CachePolicy(True, ("utterance",)))
    call = scheduler(analyze, rule)
    try:
        for index in range(3):
            reply = call.begin(str(index), "一项取消，另一项保留")
            await call.wait_settled()
            if index != 1:
                await reply.request(["intent", "intent"])
            call.finish(str(index), interrupted=False)
    finally:
        await call.close()
    assert call.summary["cache_hits"] == 2
    assert call.summary["saved_sub_requests"] == 1
    assert call.summary["direct_answers"] == 1
    assert call.summary["sub"]["requests"] == 1


async def test_percentiles_and_partial_usage_include_only_reported_values():
    clock = Clock()

    async def analyze(name, snapshot, dependencies):
        clock.now += snapshot.turn / 64
        return Result(Intent((), False), 0 if snapshot.turn == 1 else 4,
                      None if snapshot.turn == 2 else 3)

    call = scheduler(analyze, tool("intent"), clock=clock)
    try:
        for i in range(20):
            await call.begin(str(i), "好").request(["intent"])
            call.finish(str(i), interrupted=False)
    finally:
        await call.close()
    summary = call.summary
    expected = {"count": 20, "p50": round(10500 / 64, 3), "p95": 19000 / 64}
    assert summary["execution_ms"]["intent"] == summary["wait_ms"] == expected
    assert summary["sub"]["input_tokens"] == 76
    assert summary["sub"]["output_tokens"] is None
    assert summary["sub"]["known_output_tokens"] == 57
    assert summary["sub"]["missing_output_tokens"] == 1
    assert summary["peak_concurrency"] == 1


@pytest.mark.parametrize("required", [False, True])
async def test_parallel_background_success_and_optional_timeout_have_distinct_rates(required):
    clock = Clock()
    release = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        if name == "communication_state":
            await release.wait()
            return Result(CommunicationState(("简洁",)), 5, 1)
        return Result(Intent((), False), 10, 2)

    state = "communication_state"
    call = scheduler(
        analyze, tool("intent"), tool(state, required=required, result_scope="call"), clock=clock,
    )
    try:
        reply = call.begin("a", "好")
        await reply.request([state, "intent", state])
        call.finish("a", interrupted=False)
        release.set()
        await call.wait_settled()
        await call.begin("b", "继续").request(["intent"])
    finally:
        await call.close()
    summary = call.summary
    assert summary["peak_concurrency"] == 2
    assert summary["succeeded"] == summary["executions"] == 3
    assert summary["sub"]["input_tokens"] == 25
    assert summary["cancel_rate"] == 0
    assert summary["timeout_rate"] == 0.5
    assert summary["fallback_rate"] == (0.5 if required else 0)
    assert summary["fallback_reasons"] == ({"required_timeout": 1} if required else {})


async def test_early_rejection_separates_queue_and_dependency_cancellation_from_running():
    async def analyze(*args):
        await asyncio.Future()

    call = scheduler(
        analyze, tool("busy"), tool("queue", execution_policy=ExecutionPolicy.SERIAL),
        tool("child", depends_on=("busy",)), tool("critical", required=True),
        max_concurrent_tasks=1,
    )
    try:
        await call.begin("a", "好").request(["busy", "queue", "child", "critical"])
    finally:
        await call.close()
    summary = call.summary
    assert summary["peak_concurrency"] == summary["executions"] == summary["cancelled"] == 1
    assert summary["queue_cancelled"] == summary["waiting_cancelled"] == 1
    assert summary["cancel_reasons"] == {"unused": 1}
    assert summary["cancel_rate"] == 1
    assert summary["rejected"] == 1 and summary["reject_reasons"] == {"call_limit": 1}
    assert summary["fallback_reasons"] == {"required_rejected": 1}
    assert summary["timeout_batches"] == 0


@pytest.mark.parametrize("reason", ["interrupted", "hangup"])
async def test_unsettled_batch_excluded_even_if_waiter_has_not_resumed(reason):
    started = asyncio.Event()

    async def analyze(*args):
        started.set()
        await asyncio.Future()

    call = scheduler(analyze, tool("intent"))
    reply = call.begin("a", "好")
    task = asyncio.create_task(reply.request(["intent"]))
    try:
        await asyncio.wait_for(started.wait(), 1)
        if reason == "interrupted":
            call.finish("a", interrupted=True)
    finally:
        await call.close()
    with pytest.raises(asyncio.CancelledError):
        await task
    summary = call.summary
    assert summary["unsettled_batches"] == 1 and summary["batches"] == 0
    assert summary["fallback_rate"] is summary["timeout_rate"] is None
    assert summary["cancel_reasons"] == {reason: 1}
    assert summary["sub"]["input_tokens"] is None


async def test_execution_timeout_failure_and_hangup_task_are_mutually_exclusive():
    async def analyze(name, snapshot, dependencies):
        if name == "slow":
            await asyncio.Future()
        if name == "broken":
            raise ValueError("私有错误")
        return Result(Intent((), False), 3, 4)

    call = scheduler(
        analyze, tool("slow", execution_timeout_ms=20), tool("broken"),
        Rule("last", (Trigger(EventKind.HANGUP),)),
    )
    await call.begin("a", "好").request(["slow", "broken"])
    await call.close()
    summary = call.summary
    assert summary["executions"] == 3
    assert summary["succeeded"] == summary["failed"] == summary["execution_timeouts"] == 1
    assert summary["execution_ms"]["last"]["count"] == 1
    assert summary["cancelled"] == summary["timeout_batches"] == 0
    assert summary["sub"]["missing_input_tokens"] == 2
    assert summary["sub"]["known_input_tokens"] == 3
    assert "私有错误" not in repr(summary)


async def test_summary_failure_cannot_break_cleanup_or_leak_exception_text(monkeypatch, caplog):
    def fail(*args):
        raise ValueError("私有错误详情")

    monkeypatch.setattr(ScheduleMetrics, "finalize", fail)
    call = scheduler(None, tool("intent"))
    reply = call.begin("a", "私有输入")
    await asyncio.gather(call.close(), call.close())
    assert reply.finished and call.cache_size == 0
    assert call.summary is None and call.begin("b", "迟到") is None
    assert caplog.text.count("summary_error=ValueError") == 1
    assert "私有" not in caplog.text


async def test_replaced_task_holds_peak_slot_until_analyzer_exits():
    started, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        if snapshot.turn == 1:
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
        return Result(CommunicationState(("结果",)), 4, 2)

    name = "communication_state"
    rule = Rule(name, (Trigger(EventKind.USER_TURN),), execution_policy=ExecutionPolicy.LATEST,
                result_scope="call")
    call = scheduler(analyze, rule)
    try:
        async with asyncio.timeout(2):
            call.begin("a", "好")
            await started.wait()
            call.begin("b", "改口")
            await cancelling.wait()
            release.set()
            await call.wait_settled()
    finally:
        release.set()
        await call.close()
    summary = call.summary
    assert summary["peak_concurrency"] == summary["executions"] == 2
    assert summary["succeeded"] == 1 and summary["cancel_rate"] == 0.5
    assert summary["cancel_reasons"] == {"replaced": 1}
    assert summary["sub"]["input_tokens"] == 8
