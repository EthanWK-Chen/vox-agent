"""用可控的分析器检查名额归还、前置乱序和取消竞态。"""

import asyncio

import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.dag import DagRun
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.execution import ExecutionPool, TaskState
from voice_agent.domain.conversation.memory import CallMemory, Intent, Message
from voice_agent.domain.scheduling.plan import ExecutionPolicy, Plan, Rule, SchedulePolicy


def runs(analyze, *rules, limit=2, count=4):
    plan = Plan({r.name: r for r in rules}, SchedulePolicy(max_concurrent_tasks=limit))
    pool = ExecutionPool(plan)
    events = RuntimeEvents("call")
    memory = CallMemory()
    return [
        DagRun(
            i, memory.snapshot(i, Message(str(i), "user", "好")), plan, analyze,
            events, lambda *_: None, pool=pool,
        )
        for i in range(1, count + 1)
    ]


def answer(turn):
    return Intent((str(turn),), False)


async def test_parallel_limits_are_independent_and_rejected_nodes_are_not_retried():
    release = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append((snapshot.turn, name))
        await release.wait()
        return Result(answer(snapshot.turn))

    a, b, c, d = runs(
        analyze, Rule("one", max_concurrency=1), Rule("two"),
        Rule("child", depends_on=("two",)), Rule("leaf", depends_on=("child",)),
    )
    async with asyncio.timeout(1):
        a.submit("one")
        denied = b.submit("one")
        b.submit("two")
        c.submit("leaf")
        assert await b.wait("one") is None
        assert await c.wait("leaf") is None
        assert b.execution("one").reason == "role_limit"
        assert c.execution("two").reason == "call_limit"
        assert c.execution("leaf").state == TaskState.SKIPPED
        assert c.execution("leaf").reason == "dependency_rejected"
        assert calls == [(1, "one"), (2, "two")]
        release.set()
        await asyncio.gather(a.join(), b.join())
        assert b.submit("one") is denied
        assert await denied is None
        assert await d.submit("one") == answer(4)
        assert len(calls) == 3


@pytest.mark.parametrize("capacity", [None, 2])
async def test_serial_queue_counts_only_waiters_and_preserves_fifo(capacity):
    release = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        await release.wait()
        return Result(answer(snapshot.turn))

    first, second, third, overflow = runs(
        analyze, Rule("serial", execution_policy=ExecutionPolicy.SERIAL, max_queue_size=capacity),
        limit=1,
    )
    async with asyncio.timeout(1):
        first.submit("serial")
        second.submit("serial")
        third.submit("serial")
        assert await overflow.submit("serial") is None
        assert overflow.execution("serial").reason == "queue_full"
        assert calls == [1]
        assert second.execution("serial").state == TaskState.QUEUED
        release.set()
        await asyncio.gather(first.join(), second.join(), third.join())
        assert calls == ([1, 2] if capacity is None else [1, 2, 3])


@pytest.mark.parametrize("earlier", ["success", "failed", "cancelled"])
async def test_serial_follows_submission_order_even_when_newer_dependencies_finish_first(earlier):
    release = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        if name == "parent" and snapshot.turn == 1:
            await release.wait()
            if earlier == "failed":
                raise ValueError
        if name == "serial":
            calls.append(snapshot.turn)
        return Result(answer(snapshot.turn))

    first, second, other, _ = runs(
        analyze, Rule("parent"), Rule("independent"),
        Rule("serial", execution_policy=ExecutionPolicy.SERIAL, depends_on=("parent",)),
    )
    async with asyncio.timeout(1):
        first.submit("serial")
        second.submit("serial")
        await second.wait("parent")
        # 前置等待和串行排队均未占用第二个名额。
        assert await other.submit("independent") == answer(3)
        assert not calls and second.execution("serial").state == TaskState.QUEUED
        if earlier == "cancelled":
            first.cancel()
        release.set()
        await asyncio.gather(first.join(), second.join())
        assert calls == ([1, 2] if earlier == "success" else [2])


async def test_releasing_one_role_skips_ineligible_waiters_and_wakes_another_role():
    gates = {"a": asyncio.Event(), "b": asyncio.Event()}
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append((name, snapshot.turn))
        if name in gates:
            await gates[name].wait()
        return Result(answer(snapshot.turn))

    first, second, third, fourth = runs(analyze, *(
        Rule(name, execution_policy=ExecutionPolicy.SERIAL) for name in "abc"
    ))
    async with asyncio.timeout(1):
        first.submit("a")
        second.submit("b")
        third.submit("a")
        fourth.submit("c")
        await asyncio.sleep(0)
        gates["b"].set()
        assert await fourth.wait("c") == answer(4)
        assert calls == [("a", 1), ("b", 2), ("c", 4)]
        gates["a"].set()
        assert await third.wait("a") == answer(3)


async def test_latest_ignores_older_late_dependency():
    release = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        if name == "parent" and snapshot.turn == 1:
            await release.wait()
        if name == "latest":
            calls.append(snapshot.turn)
        return Result(answer(snapshot.turn))

    first, second = runs(
        analyze, Rule("parent"),
        Rule("latest", execution_policy=ExecutionPolicy.LATEST, depends_on=("parent",),
             max_concurrency=1),
        count=2,
    )
    async with asyncio.timeout(1):
        first.submit("latest")
        assert await second.submit("latest") == answer(2)
        release.set()
        assert await first.wait("latest") is None
        assert first.execution("latest").reason == "replaced"
        assert calls == [2]


async def test_latest_replaces_queued_work_without_consuming_another_slot():
    release = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if name == "busy":
            await release.wait()
        return Result(answer(snapshot.turn))

    first, second, third, fourth = runs(
        analyze, Rule("busy"), Rule("latest", execution_policy=ExecutionPolicy.LATEST), limit=1,
    )
    async with asyncio.timeout(1):
        first.submit("busy")
        second.submit("latest")
        await asyncio.sleep(0)
        assert second.execution("latest").state == TaskState.QUEUED
        third.submit("latest")
        await asyncio.sleep(0)
        assert third.execution("latest").state == TaskState.QUEUED
        fourth.submit("latest")
        assert await second.wait("latest") is None
        assert await third.wait("latest") is None
        assert second.execution("latest").state == TaskState.CANCELLED
        assert third.execution("latest").reason == "replaced"
        assert calls == [1]
        release.set()
        assert await fourth.wait("latest") == answer(4)
        assert calls == [1, 4]


async def test_latest_rechecks_input_after_grant_before_entering_analyzer():
    release = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if name == "busy":
            await release.wait()
            # 新任务先进入事件循环的就绪队列，然后归还名额并唤醒旧待办。
            newest.submit("latest")
        return Result(answer(snapshot.turn))

    busy, older, newest = runs(
        analyze, Rule("busy"), Rule("latest", execution_policy=ExecutionPolicy.LATEST),
        count=3, limit=1,
    )
    async with asyncio.timeout(1):
        busy.submit("busy")
        older.submit("latest")
        await asyncio.sleep(0)
        release.set()
        assert await older.wait("latest") is None
        assert older.execution("latest").started_at is None
        assert await newest.wait("latest") == answer(3)
        assert calls == [1, 3]


@pytest.mark.parametrize("when", ["before_start", "queued", "granted"])
async def test_cancel_before_analyzer_starts_never_leaks_a_serial_slot(when):
    calls = []
    release = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if name == "busy":
            await release.wait()
            if when == "granted":
                # 当前协程还名额后、排队协程恢复前插话。
                asyncio.get_running_loop().call_soon(second.cancel)
        return Result(answer(snapshot.turn))

    first, second, third, _ = runs(
        analyze, Rule("busy"), Rule("serial", execution_policy=ExecutionPolicy.SERIAL), limit=1,
    )
    async with asyncio.timeout(1):
        first.submit("busy")
        second.submit("serial")
        if when == "before_start":
            second.cancel()
        await asyncio.sleep(0)
        if when == "queued":
            second.cancel()
        release.set()
        await second.join()
        assert second.execution("serial").state == TaskState.CANCELLED
        assert await third.submit("serial") == answer(3)
        assert calls == [1, 3]


@pytest.mark.parametrize("seconds,limit,expected", [
    (3, None, TaskState.TIMED_OUT),
    (10, 15000, TaskState.SUCCEEDED),
    (16, 15000, TaskState.TIMED_OUT),
])
async def test_execution_checks_completion_time_even_if_timer_has_not_run(seconds, limit, expected):
    now = 0
    calls = []

    async def analyze(name, snapshot, dependencies):
        nonlocal now
        calls.append(name)
        now += seconds
        return Result(answer(1), 20, 4)

    plan = Plan({"a": Rule("a", execution_timeout_ms=limit)})
    pool = ExecutionPool(plan, clock=lambda: now)
    run = DagRun(1, CallMemory().snapshot(1), plan, analyze, RuntimeEvents("test"),
                 lambda *_: None, pool=pool)
    result = await run.submit("a")
    assert run.execution("a").state == expected
    assert run.execution("a").elapsed_ms == seconds * 1000
    assert result == (answer(1) if expected == TaskState.SUCCEEDED else None)
    assert await run.submit("a") == result
    assert calls == ["a"]


async def test_execution_timeout_finishes_waiting_before_cleanup_but_does_not_release_slot():
    notices, results, calls = [], [], []
    cancelled, release = asyncio.Event(), asyncio.Event()

    async def record(event):
        notices.append(event)

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        if name == "slow":
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
        return Result(answer(1), 10, 2)

    plan = Plan({
        "slow": Rule("slow", execution_timeout_ms=25),
        "child": Rule("child", depends_on=("slow",)),
        "busy": Rule("busy"), "later": Rule("later"),
    }, SchedulePolicy(max_concurrent_tasks=1))
    events = RuntimeEvents("test", (record,))
    run = DagRun(1, CallMemory().snapshot(1), plan, analyze, events,
                 lambda name, value: results.append((name, value)))
    try:
        async with asyncio.timeout(2):
            assert await run.submit("child") is None
            await cancelled.wait()
            assert await run.submit("slow") is None
            assert await run.submit("busy") is None
            assert run.execution("busy").reason == "call_limit"
            assert run.execution("slow").elapsed_ms >= 25
            release.set()
            await run.join()
            assert await run.submit("later") == answer(1)
            assert calls == ["slow", "later"]
            assert [r for name, r in results if name == "slow"] == [None]
            slow = [e for e in notices if e.agent == "slow"]
            assert [e.kind for e in slow] == ["agent_started", "agent_execution_timeout"]
            assert slow[-1].limit_ms == 25 and slow[-1].input_tokens is None
    finally:
        release.set()
        run.cancel()
        await run.join()
        await events.close()


async def test_queue_and_parent_time_do_not_reduce_execution_budget():
    now = 0
    release = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        nonlocal now
        if name == "first":
            await release.wait()
        now += 1
        return Result(answer(1))

    plan = Plan({
        "first": Rule("first", execution_timeout_ms=15000),
        "parent": Rule("parent", execution_policy=ExecutionPolicy.SERIAL),
        "child": Rule("child", depends_on=("parent",)),
    }, SchedulePolicy(max_concurrent_tasks=1))
    run = DagRun(1, CallMemory().snapshot(1), plan, analyze, RuntimeEvents("test"),
                 lambda *_: None, pool=ExecutionPool(plan, clock=lambda: now))
    run.submit("first")
    run.submit("child")
    await asyncio.sleep(0)
    assert run.execution("parent").state == TaskState.QUEUED
    now = 8
    release.set()
    assert await asyncio.wait_for(run.wait("child"), 1) == answer(1)
    assert run.execution("parent").started_at == 9
    assert run.execution("child").started_at == 10
    assert run.execution("child").elapsed_ms == 1000


@pytest.mark.parametrize("replace_child", [True, False])
async def test_replaced_parent_serves_only_existing_descendants_until_last_owner_exits(replace_child):
    release, started, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    received, calls = [], []

    async def analyze(name, snapshot, dependencies):
        calls.append((snapshot.turn, name))
        if name == "root" and snapshot.turn == 1:
            started.set()
            try:
                await release.wait()
            finally:
                stopped.set()
        if name in ("middle", "child"):
            return Result(next(iter(dependencies.values())))
        return Result(answer(snapshot.turn))

    plan = Plan({
        "root": Rule("root", execution_policy=ExecutionPolicy.LATEST),
        "middle": Rule("middle", depends_on=("root",)),
        "child": Rule("child", depends_on=("middle",), result_scope="call",
                      execution_policy=ExecutionPolicy.LATEST),
        "other": Rule("other"),
    })
    pool = ExecutionPool(plan)
    old, new = [
        DagRun(i, CallMemory().snapshot(i), plan, analyze, RuntimeEvents("test"),
               lambda name, value, turn=i: received.append((turn, name, value)), pool=pool)
        for i in (1, 2)
    ]
    try:
        async with asyncio.timeout(1):
            old.submit("child")
            old.submit("other")
            old.release_turn()
            await started.wait()
            assert old.execution("other").reason == "unused"
            assert await new.submit("root") == answer(2)
            assert old.execution("root").replaced and not stopped.is_set()
            assert await old.wait("root") is None
            if replace_child:
                assert await new.submit("child") == answer(2)
                await stopped.wait()
                assert await old.wait("child") is None
                assert old.execution("middle").reason == "unused"
                assert (1, "child") not in calls
            else:
                release.set()
                assert await old.wait("child") == answer(1)
                assert (1, "child", answer(1)) in received
            assert (1, "root", answer(1)) not in received
    finally:
        release.set()
        old.cancel()
        new.cancel()
        await asyncio.gather(old.join(), new.join())


async def test_batch_release_keeps_other_waiters_until_they_leave():
    started, stopped = asyncio.Event(), asyncio.Event()

    async def analyze(*args):
        started.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()

    run, = runs(analyze, Rule("shared"), count=1)
    async with asyncio.timeout(1):
        run.submit("shared")
        waiter = asyncio.create_task(run.wait("shared"))
        await started.wait()
        run.release_turn()
        assert not stopped.is_set()
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        await stopped.wait()
        assert run.execution("shared").reason == "unused"
        await run.join()
