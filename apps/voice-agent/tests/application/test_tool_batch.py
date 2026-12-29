"""按需批次的实际等待、剩余预算与任务归属。"""

import asyncio
from contextlib import asynccontextmanager

import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.domain.conversation.memory import CommunicationState, Intent
from voice_agent.domain.scheduling.batch import FallbackReason, TargetState
from voice_agent.domain.scheduling.plan import CachePolicy, ExecutionPolicy, Plan, Rule, SchedulePolicy


def tool(name, **options):
    return Rule(name, on_demand=True, **options)


@asynccontextmanager
async def schedule(analyze, *rules, policy=SchedulePolicy(), **options):
    notices = []

    async def record(event):
        notices.append(event)

    plan = Plan({rule.name: rule for rule in rules}, policy)
    call = CallScheduler("call", plan, analyze, events=RuntimeEvents("call", (record,)), **options)
    try:
        async with asyncio.timeout(3):
            yield call, notices
    finally:
        await call.close()


async def test_chain_spends_remaining_budget_only():
    now = 0.0
    budgets = []
    started = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        nonlocal now
        if name == "parent":
            now = 0.3
            return Result(Intent(("parent",), False))
        started.set()
        await asyncio.Future()

    async def wait(pending, remaining):
        nonlocal now
        budgets.append(remaining)
        if len(budgets) == 1:
            await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        else:
            await started.wait()
            now += remaining

    async with schedule(
        analyze, tool("parent"), tool("child", depends_on=("parent",)),
        clock=lambda: now, wait=wait,
    ) as (call, notices):
        reply = call.begin("m1", "好")
        assert await reply.request(["child"]) == [None]
        assert budgets == pytest.approx([0.5, 0.2])
        assert reply.batch.elapsed_ms == 500
        assert reply.batch.decision.fallback_reason == FallbackReason.ALL_TIMEOUT
        await call.wait_settled()
        assert [e.agent for e in notices if e.kind == "agent_timeout"] == ["child"]


@pytest.mark.parametrize("completed", [0.49, 0.5, 0.501])
async def test_completion_time_controls_acceptance_and_cache_even_if_waiter_wakes_late(completed):
    now = 0.0
    intent = Intent(("办理",), False)

    async def analyze(*args):
        nonlocal now
        now = completed
        return Result(intent)

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
        now = 0.6

    rule = tool("intent", cache=CachePolicy(True, ("utterance",)))
    async with schedule(analyze, rule, clock=lambda: now, wait=wait) as (call, notices):
        reply = call.begin("m1", "办理")
        accepted = completed <= 0.5
        assert await reply.request(["intent"]) == [intent if accepted else None]
        call.finish("m1", interrupted=False)
        assert call.cache_size == int(accepted)
        await asyncio.sleep(0)
        assert [e.reason for e in notices if e.kind == "agent_timeout"] == (
            [] if accepted else ["late"]
        )


@pytest.mark.parametrize("required", [True, False])
async def test_parallel_partial_results_keep_order_deduplicate_and_report_once(required):
    now = 0.0
    calls = []
    intent = Intent(("确认",), False)

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        if name == "slow":
            await asyncio.Future()
        return Result(intent)

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.sleep(0)
        if not any(task.done() for task in pending):
            now += remaining

    async with schedule(
        analyze, tool("slow", required=required), tool("fast"), clock=lambda: now, wait=wait,
    ) as (call, notices):
        reply = call.begin("m1", "好")
        names = ["unknown", "slow", "fast", "slow", "fast"]
        assert await reply.request(names) == [None, None, intent, None, intent]
        assert calls == ["slow", "fast"]
        assert reply.batch.decision.fallback_reason == (
            FallbackReason.REQUIRED_TIMEOUT if required else None
        )
        with pytest.raises(ValueError, match="one tool batch"):
            await reply.request(["fast"])
        await call.wait_settled()
        timeouts = [e for e in notices if e.kind == "agent_timeout"]
        assert len(timeouts) == 1
        event = timeouts[0]
        assert (event.agent, event.required, event.reason) == ("slow", required, "cancelled")
        assert event.batch_id == reply.batch.batch_id
        assert event.elapsed_ms == event.limit_ms == 500
        assert [e.reason for e in notices if e.kind == "agent_fallback"] == (
            ["required_timeout"] if required else []
        )


async def test_unauthorized_tools_never_create_a_batch():
    async with schedule(None, tool("intent")) as (call, notices):
        reply = call.begin("m1", "好")
        assert await reply.request(["invalid", "invalid"]) == [None, None]
        assert reply.batch is None
        assert notices == []


async def test_prefetch_and_serial_queue_share_only_time_since_tool_request():
    now = 0.0
    started = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        started.set()
        await asyncio.Future()

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.sleep(0)
        assert remaining == pytest.approx(0.3)
        now += remaining

    async with schedule(
        analyze, tool("prefetched", prefetch=True), tool("queued", execution_policy=ExecutionPolicy.SERIAL),
        policy=SchedulePolicy(max_concurrent_tasks=1, wait_timeout_ms=300),
        clock=lambda: now, wait=wait,
    ) as (call, notices):
        reply = call.begin("m1", "好")
        await started.wait()
        now = 0.8
        assert await reply.request(["prefetched", "queued"]) == [None, None]
        assert reply.batch.elapsed_ms == pytest.approx(300)
        assert reply.batch.decision.fallback_agents == ("prefetched", "queued")
        await call.wait_settled()
        assert calls == ["prefetched"]
        assert [e.agent for e in notices if e.kind == "agent_timeout"] == ["prefetched", "queued"]


@pytest.mark.parametrize("indirect", [False, True])
@pytest.mark.parametrize("required", [False, True])
async def test_capacity_rejection_only_inherits_criticality_from_requested_target(indirect, required):
    now = 0.0
    success = Intent(("fast",), False)

    async def analyze(name, snapshot, dependencies):
        if name == "fast":
            return Result(success)
        await asyncio.Future()

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.sleep(0)
        if not any(task.done() for task in pending):
            now += remaining

    async with schedule(
        analyze, tool("fast", prefetch=True), tool("busy"), tool("parent", required=not required),
        tool("mid", depends_on=("parent",)), tool("target", required=required,
                                                 depends_on=("mid",) if indirect else ()),
        policy=SchedulePolicy(max_concurrent_tasks=1), clock=lambda: now, wait=wait,
    ) as (call, notices):
        reply = call.begin("m1", "好")
        await call.wait_settled()
        assert await reply.request(["fast", "busy", "target"]) == [success, None, None]
        decision = reply.batch.decision
        assert decision.targets[2].state == TargetState.REJECTED
        assert decision.fallback_agents == (("target",) if required else ())
        assert decision.fallback_reason == (FallbackReason.REQUIRED_REJECTED if required else None)
        assert reply.batch.elapsed_ms == (0 if required else 500)
        await call.wait_settled()
        assert [e.agent for e in notices if e.kind == "agent_timeout"] == (
            [] if required else ["busy"]
        )


@pytest.mark.parametrize("hangup", [False, True])
async def test_interruption_wins_at_deadline(hangup):
    now = 0.0

    async def analyze(*args):
        await asyncio.Future()

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.sleep(0)
        now += remaining
        if hangup:
            call.close()
        else:
            call.finish("m1", interrupted=True)

    async with schedule(analyze, tool("slow"), clock=lambda: now, wait=wait) as (call, notices):
        reply = call.begin("m1", "好")
        with pytest.raises(asyncio.CancelledError):
            await reply.request(["slow"])
        await asyncio.sleep(0)
        assert reply.batch is None
        assert not any(e.kind in ("agent_timeout", "agent_fallback") for e in notices)


async def test_execution_timeout_does_not_count_as_wait_timeout():
    async def analyze(*args):
        await asyncio.Future()

    async with schedule(analyze, tool("slow", required=True, execution_timeout_ms=20)) as (call, notices):
        reply = call.begin("m1", "好")
        assert await reply.request(["slow"]) == [None]
        assert reply.batch.decision.targets[0].state == TargetState.UNAVAILABLE
        assert reply.batch.decision.fallback_reason is None
        assert [e.kind for e in notices] == ["agent_started", "agent_execution_timeout"]


async def test_background_retains_recursive_inputs_and_cancels_unrelated_branch():
    now = 0.0
    release = asyncio.Event()
    calls = []
    state = "communication_state"

    async def analyze(name, snapshot, dependencies):
        calls.append((name, tuple(dependencies)))
        if name == "root":
            await release.wait()
        if name == "other":
            await asyncio.Future()
        if name == state:
            return Result(CommunicationState(("简短",)))
        return Result(Intent((name,), False))

    async def wait(pending, remaining):
        nonlocal now
        await asyncio.sleep(0)
        now += remaining

    async with schedule(
        analyze, tool("root", cache=CachePolicy(True, ("utterance",))),
        tool("mid", depends_on=("root",)), tool(state, result_scope="call", depends_on=("mid",)),
        tool("other"), clock=lambda: now, wait=wait,
    ) as (call, notices):
        reply = call.begin("m1", "请简短")
        results = await reply.request(["root", state, "other"])
        batch = reply.batch
        assert batch.decision.fallback_reason == FallbackReason.ALL_TIMEOUT
        call.finish("m1", interrupted=False)
        release.set()
        await call.wait_settled()
        assert results == [None, None, None]
        assert reply.batch is batch
        assert calls == [("root", ()), ("other", ()), ("mid", ("root",)), (state, ("mid",))]
        assert call.cache_size == 1
        assert call.begin("m2", "好").snapshot.signals == ("简短",)
        assert [(e.agent, e.reason) for e in notices if e.kind == "agent_timeout"] == [
            ("root", "background"), (state, "background"), ("other", "cancelled"),
        ]
        assert [e.reason for e in notices if e.kind == "agent_fallback"] == ["all_timeout"]


@pytest.mark.parametrize("scope", ["call", "turn"])
async def test_real_loop_limits_one_second_analysis_to_half_second_of_waiting(scope):
    finished = False
    name = "communication_state" if scope == "call" else "intent"

    async def analyze(*args):
        nonlocal finished
        await asyncio.sleep(1)
        finished = True
        return Result(CommunicationState(("简短",)) if scope == "call" else Intent(("好",), False))

    async with schedule(analyze, tool(name, result_scope=scope)) as (call, notices):
        reply = call.begin("m1", "请简短")
        result = await reply.request([name])
        print(f"{scope}: wait={reply.batch.elapsed_ms:.3f} ms, fallback={reply.batch.decision.fallback_reason}")
        assert 500 <= reply.batch.elapsed_ms <= 550
        assert reply.batch.decision.fallback_reason == FallbackReason.ALL_TIMEOUT
        assert not finished
        call.finish("m1", interrupted=False)
        await call.wait_settled()
        assert result == [None]
        assert finished == (scope == "call")
        assert call.begin("m2", "好").snapshot.signals == (("简短",) if scope == "call" else ())
        assert [e.reason for e in notices if e.kind == "agent_timeout"] == [
            "background" if scope == "call" else "cancelled"
        ]
        assert [e.reason for e in notices if e.kind == "agent_fallback"] == ["all_timeout"]
        print(f"{scope}: finished={finished}, timeout action={'background' if scope == 'call' else 'cancelled'}")
