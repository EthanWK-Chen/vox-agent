import asyncio
from collections import Counter
from dataclasses import replace

import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.domain.conversation.memory import (
    Change, CommunicationState, Intent, Message, Needs,
)
from voice_agent.domain.scheduling.plan import (
    CachePolicy, EventKind, ExecutionPolicy, Plan, Rule, SchedulePolicy, Trigger,
)


def example():
    return load_schedule("scheduling.example.yaml").plan


def plan(*rules):
    return Plan({rule.name: rule for rule in rules})


async def unused(*args):
    raise AssertionError("unexpected analysis")


async def test_all_entry_points_share_call_capacity_but_another_call_is_independent():
    started, release = asyncio.Event(), asyncio.Event()
    notices = []
    calls = []

    async def observe(event):
        notices.append(event)

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        if name == "startup":
            started.set()
            await release.wait()
        return Result(Intent((name,), False))

    rules = Plan({
        "startup": Rule("startup", (Trigger(EventKind.CONNECTED),)),
        "automatic": Rule("automatic", (Trigger(EventKind.USER_TURN),), on_demand=True),
        "round": Rule("round", (Trigger(EventKind.ROUND, 1),)),
        "prefetch": Rule("prefetch", on_demand=True, prefetch=True),
        "tool": Rule("tool", on_demand=True),
    }, SchedulePolicy(max_concurrent_tasks=1))
    one = CallScheduler("one", rules, analyze, events=RuntimeEvents("one", (observe,)))
    two = CallScheduler("two", rules, analyze)
    try:
        async with asyncio.timeout(1):
            one.connect()
            await started.wait()
            reply = one.begin("first", "好")
            assert await reply.request(["automatic", "prefetch", "tool", "tool"]) == [None] * 4
            assert calls == ["startup"]
            two.connect()
            await asyncio.sleep(0)
            assert calls == ["startup", "startup"]
            rejected = [e for e in notices if e.kind == "agent_rejected"]
            assert Counter(e.agent for e in rejected) == {
                "automatic": 1, "round": 1, "prefetch": 1, "tool": 1,
            }
            assert all(e.reason == "call_limit" for e in rejected)
            release.set()
            await one.wait_settled()
            assert await one.begin("next", "好").request(["tool"]) == [Intent(("tool",), False)]
    finally:
        release.set()
        await asyncio.gather(one.close(), two.close())


async def test_interrupted_execution_keeps_its_slot_until_analyzer_really_exits():
    started, cancelling, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if snapshot.turn == 1:
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelling.set()
                await release.wait()
        return Result(CommunicationState(("简短",)))

    name = "communication_state"
    call = CallScheduler("call", plan(Rule(name, on_demand=True, max_concurrency=1)), analyze)
    try:
        async with asyncio.timeout(1):
            first = call.begin("first", "好")
            waiting = asyncio.create_task(first.request([name]))
            await started.wait()
            call.finish("first", interrupted=True)
            await cancelling.wait()
            assert await call.begin("next", "继续").request([name]) == [None]
            assert calls == [1]
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await waiting
            later = call.begin("later", "继续")
            assert not later.snapshot.signals
            assert await later.request([name]) == [CommunicationState(("简短",))]
            assert calls == [1, 3]
    finally:
        release.set()
        await call.close()


async def test_cached_needs_resolve_recovery_reference_against_current_turn():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if snapshot.current.text == "确认":
            return Result(Needs((Change("预算", "100元", "h1"),)))
        if snapshot.current.text == "撤销":
            return Result(Needs((Change("预算", None),)))
        return Result(Needs(()))

    rule = Rule(
        "needs", on_demand=True, result_scope="call",
        cache=CachePolicy(True, ("utterance", "history", "known_needs")),
    )
    call = CallScheduler("test", plan(rule), analyze)
    try:
        # 两次提出预算时均打断回复，下一轮由需求分析补提。第二次 h1 指向第 4 轮。
        for i, text in enumerate(("预算100元", "确认", "撤销", "预算100元", "确认"), 1):
            reply = call.begin(str(i), text)
            if i == 3:
                assert reply.snapshot.needs == {"预算": "100元"}
            if i == 5:
                assert not reply.snapshot.needs and reply.snapshot.sources["h1"].turn == 4
            answer, = await reply.request(["needs"])
            assert answer is not None
            call.finish(str(i), interrupted=i in (1, 4))
        assert calls == [1, 2, 3, 4]
        final = call.begin("6", "继续").snapshot
        assert final.needs == {"预算": "100元"} and not final.pending
    finally:
        await call.close()


@pytest.mark.parametrize("interrupt_first", [True, False])
async def test_hangup_retries_cleanup_without_recounting_cancellation(interrupt_first):
    started, cleaning, exited = asyncio.Event(), asyncio.Event(), asyncio.Event()
    notices = []

    async def observe(event):
        notices.append(event)

    async def analyze(name, snapshot, dependencies):
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cleaning.set()
            await asyncio.Future()
        finally:
            exited.set()

    call = CallScheduler("call", example(), analyze, events=RuntimeEvents("call", (observe,)))
    before = asyncio.all_tasks()
    async with asyncio.timeout(1):
        call.begin("first", "取消续费")
        await started.wait()
        if interrupt_first:
            call.finish("first", interrupted=True)
            await cleaning.wait()
        closing = call.close()
        assert closing is call.close()
        await closing
    assert cleaning.is_set() and exited.is_set()
    assert not asyncio.all_tasks() - before
    assert [e.reason for e in notices if e.kind == "agent_cancelled"] == [
        "interrupted" if interrupt_first else "hangup"
    ]
    assert call.summary and call.cache_size == 0


async def test_close_cancels_queue_and_running_tasks_before_hangup():
    started = asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        if name == "serial":
            started.set()
            await asyncio.Event().wait()
        return Result(Intent((), True))

    rules = Plan({
        "serial": Rule("serial", (Trigger(EventKind.USER_TURN),),
                       execution_policy=ExecutionPolicy.SERIAL),
        "cleanup": Rule("cleanup", (Trigger(EventKind.HANGUP),)),
    }, SchedulePolicy(max_concurrent_tasks=1))
    call = CallScheduler("call", rules, analyze)
    before = asyncio.all_tasks()
    async with asyncio.timeout(1):
        call.begin("first", "好")
        await started.wait()
        call.finish("first", interrupted=False)
        call.begin("second", "继续")
        await asyncio.sleep(0)
        await asyncio.gather(call.close(), call.close())
        assert calls == ["serial", "cleanup"]
        assert not asyncio.all_tasks() - before


@pytest.mark.parametrize("timing", ["before", "during", "ignored", "automatic", "failed"])
async def test_prefetched_analysis_is_only_committed_when_used(timing):
    started, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
    calls = Counter()
    state = CommunicationState(("分步讲",))

    async def analyze(name, snapshot, dependencies):
        calls[snapshot.turn] += 1
        started.set()
        await release.wait()
        finished.set()
        if timing == "failed":
            raise ValueError("invalid")
        return Result(state)

    name = "communication_state"
    triggers = (Trigger(EventKind.ROUND, 1),) if timing == "automatic" else ()
    rule = Rule(name, triggers, on_demand=True, prefetch=True)
    call = CallScheduler("call", plan(rule), analyze)
    try:
        async with asyncio.timeout(2):
            reply = call.begin("first", "详细一点")
            await started.wait()
            if timing == "during":
                waiter = asyncio.create_task(reply.request([name, name]))
                await asyncio.sleep(0)
                assert not waiter.done()
            release.set()
            await finished.wait()
            if timing == "during":
                assert await waiter == [state, state]
            elif timing in ("before", "failed"):
                result = None if timing == "failed" else state
                assert await reply.request([name, name]) == [result, result]
            call.finish("first", interrupted=False)
            assert calls[1] == 1
            snapshot = call.begin("next", "好").snapshot
            assert snapshot.signals == (() if timing in ("ignored", "failed") else state.signals)
    finally:
        await call.close()


async def test_prefetch_used_as_dependency_and_interrupt_do_not_leak_results():
    started, cancelled = asyncio.Event(), asyncio.Event()
    calls = Counter()

    async def analyze(name, snapshot, dependencies):
        calls[name] += 1
        if name == "communication_state":
            return Result(CommunicationState(("赶时间",)))
        assert dependencies["communication_state"].signals == ("赶时间",)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    call = CallScheduler("call", plan(
        Rule("communication_state", on_demand=True, prefetch=True),
        Rule("intent", on_demand=True, depends_on=("communication_state",)),
    ), analyze)
    try:
        async with asyncio.timeout(2):
            reply = call.begin("one", "先等等")
            waiter = asyncio.create_task(reply.request(["intent"]))
            await started.wait()
            call.finish("one", interrupted=True)
            with pytest.raises(asyncio.CancelledError):
                await waiter
            await cancelled.wait()
            assert calls["communication_state"] == 1
            assert call.begin("two", "继续").snapshot.signals == ()
    finally:
        await call.close()


async def test_first_message_connects_and_duplicate_events_do_not_count(caplog):
    events = []

    def faulty(event):
        raise RuntimeError("private message")

    rule = Rule("observe", (
        Trigger(EventKind.ROUND, 2), Trigger(EventKind.ROUND, 4),
    ))
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot)
        return Result(Intent((), True))

    call = CallScheduler(
        "one", plan(rule), analyze, listeners={"broken": faulty, "ok": events.append},
    )
    assert call.begin("blank", "  ") is None
    assert not events
    replies = []
    for i in range(4):
        reply = call.begin(str(i), "好")
        replies.append(reply)
        call.connect()
        assert call.begin(str(i), "好") is None
        assert reply.snapshot.turn == i + 1
        call.finish(str(i), interrupted=False)
    await asyncio.sleep(0)
    closing = call.close()
    assert closing is call.close()
    assert call.begin("late", "好") is None
    await closing
    call.connect()
    assert [e.kind.value for e in events] == [
        "connected", "user_turn", "user_turn", "round", "user_turn", "user_turn", "round", "hangup",
    ]
    assert [e.sequence for e in events] == list(range(1, 9))
    assert [e.turn for e in events] == [0, 1, 2, 2, 3, 4, 4, 4]
    assert calls == [replies[1].snapshot, replies[3].snapshot]
    assert "private message" not in caplog.text


async def test_unconnected_exit_does_not_trigger_hangup():
    events = []
    call = CallScheduler("test", plan(), unused, listeners={"record": events.append})
    await call.close()
    call.connect()
    assert not events


@pytest.mark.parametrize("fail", [False, True])
async def test_example_automatic_and_requested_tasks_share_one_execution(fail):
    calls = []
    blocked = asyncio.Event()
    status_started = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        calls.append((name, snapshot.turn))
        if name == "needs":
            await blocked.wait()
            return Result(Needs(()))
        if name == "communication_state":
            status_started.set()
            if fail:
                raise RuntimeError("unavailable")
            return Result(CommunicationState(("简短",)))
        return Result(Intent(("改预算",), False))

    call = CallScheduler("one", example(), analyze)
    assert call.tools == ("intent", "communication_state")
    for i in ("m1", "m2"):
        call.begin(i, "好")
        call.finish(i, interrupted=False)
    reply = call.begin("m3", "改为150元")
    await asyncio.wait_for(status_started.wait(), 1)
    tools = ["intent", "communication_state", "communication_state", "needs", "unknown"]
    results = await asyncio.wait_for(reply.request(tools), 1)
    status = None if fail else CommunicationState(("简短",))
    assert results == [Intent(("改预算",), False), status, status, None, None]
    assert not blocked.is_set()
    with pytest.raises(ValueError, match="one tool batch"):
        await reply.request(["intent"])
    # 前两轮未获得执行机会就被新输入替换，第三轮须接手其原话。
    assert [e.turn for e in reply.snapshot.sources.values()] == [1, 2, 3]
    assert Counter(calls) == Counter([("needs", 3), ("intent", 3), ("communication_state", 3)])
    assert not reply.snapshot.signals
    call.finish("m3", interrupted=False)
    assert call.begin("m4", "好").snapshot.signals == (() if fail else ("简短",))
    await call.close()


async def test_late_completion_after_normal_playback_can_feed_successor_but_not_change_snapshot():
    release = asyncio.Event()
    done = asyncio.Event()
    seen = []

    async def analyze(name, snapshot, dependencies):
        seen.append((name, snapshot, dict(dependencies)))
        if name == "needs":
            await release.wait()
            return Result(Needs((Change("预算", "150元"),)))
        done.set()
        return Result(CommunicationState(("简短",)))

    call = CallScheduler("one", plan(
        Rule("communication_state", (Trigger(EventKind.ROUND, 1),), True, ("needs",)),
        Rule("needs", (Trigger(EventKind.USER_TURN),)),
    ), analyze)
    reply = call.begin("m1", "预算150元")
    call.finish("m1", interrupted=False)
    with pytest.raises(asyncio.CancelledError):
        await reply.request(["communication_state"])
    later = call.begin("m2", "就按刚才的")
    assert [e.message.text for e in later.snapshot.pending] == ["预算150元"]
    assert not later.snapshot.needs
    release.set()
    await asyncio.wait_for(done.wait(), 1)
    assert not later.snapshot.needs
    assert call.begin("m3", "好").snapshot.needs == {"预算": "150元"}
    dependency = next(d for name, snap, d in seen if name == "communication_state" and snap.turn == 1)
    assert dependency == {"needs": Needs((Change("预算", "150元"),))}
    await call.close()


async def test_tool_cannot_bypass_authorization_of_inactive_dependency():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        return Result(Intent((), True))

    call = CallScheduler("one", plan(
        Rule("intent", (Trigger(EventKind.ROUND, 2),)),
        Rule("other", on_demand=True, depends_on=("intent",)),
    ), analyze)
    assert await call.begin("m1", "好").request(["other"]) == [None]
    assert not calls
    assert await call.begin("m2", "好").request(["other"]) == [Intent((), True)]
    assert calls == ["intent", "other"]
    await call.close()


async def test_interrupt_discards_staged_and_cancellation_resistant_results():
    started = asyncio.Event()
    stopped = asyncio.Event()
    notices = []

    async def observe(event):
        notices.append(event)

    async def analyze(name, snapshot, dependencies):
        if name == "needs":
            return Result(Needs((Change("预算", "150元"),)), 20, 4)
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.set()
            return Result(CommunicationState(("简短",)))

    events = RuntimeEvents("one", (observe,))
    call = CallScheduler("one", example(), analyze, events=events)
    reply = call.begin("m1", "预算150元")
    waiting = asyncio.create_task(reply.request(["communication_state"]))
    await asyncio.wait_for(started.wait(), 1)
    call.finish("m1", interrupted=True)
    events.interrupted("speech", 1)
    events.interrupted("speech", 1)
    assert not stopped.is_set()
    later = call.begin("m2", "先听我说")
    assert later.snapshot.sources["h1"].message.id == "m1"
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert stopped.is_set()
    assert not later.snapshot.signals
    assert not later.snapshot.needs
    await call.close()
    first = [e for e in notices if e.turn == 1]
    assert Counter(e.kind for e in first) == {
        "agent_started": 2, "agent_completed": 1, "speech_interrupted": 1, "agent_cancelled": 1,
    }
    assert next(e for e in first if e.kind == "agent_cancelled").reason == "interrupted"
    success = next(e for e in first if e.kind == "agent_completed")
    assert (success.input_tokens, success.output_tokens) == (20, 4)


async def test_timers_skip_missed_ticks_and_busy_tasks_but_do_not_block_other_work():
    now = 100.0
    calls, events = [], []
    slow = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        calls.append((name, snapshot.turn))
        if name == "slow":
            await slow.wait()
        return Result(Intent((), True))

    timer = Trigger(EventKind.TIMER, 2)
    call = CallScheduler("test", plan(
        Rule("slow", (timer,)),
        Rule("fast", (timer,)),
        Rule("other", (Trigger(EventKind.TIMER, 3),)),
    ), analyze, listeners={"observe": events.append}, clock=lambda: now)
    call.connect()
    now += 2
    call.poll_timers()
    await asyncio.sleep(0)
    call.begin("m1", "好")
    now += 11
    call.poll_timers()
    call.poll_timers()
    await asyncio.sleep(0)
    assert calls == [("slow", 0), ("fast", 0), ("fast", 1), ("other", 1)]
    slow.set()
    await asyncio.sleep(0)
    now += 1
    call.poll_timers()
    await asyncio.sleep(0)
    assert calls[-2:] == [("slow", 1), ("fast", 1)]
    assert [(e.period, e.elapsed_ms) for e in events if e.kind == EventKind.TIMER] == [
        (2, 2000), (2, 13000), (3, 13000), (2, 14000),
    ]
    await call.close()
    now += 10
    call.poll_timers()
    assert events[-1].kind == EventKind.HANGUP


async def test_hangup_reads_committed_state_only_once_and_calls_do_not_share_state():
    records = []

    async def analyze(name, snapshot, dependencies):
        if name == "needs":
            return Result(Needs((Change("预算", snapshot.current.text),)))
        records.append((name, dict(snapshot.needs), snapshot.pending))
        return Result(Intent((), True))

    rules = plan(
        Rule("needs", (Trigger(EventKind.USER_TURN),), True),
        Rule("cleanup", (Trigger(EventKind.HANGUP),)),
    )
    one, two = CallScheduler("one", rules, analyze), CallScheduler("two", rules, analyze)
    await one.begin("m1", "100元").request(["needs"])
    one.finish("m1", interrupted=False)
    await one.begin("m2", "200元").request(["needs"])
    assert not two.begin("m1", "好").snapshot.needs
    await asyncio.gather(one.close(), one.close(), two.close())
    assert len(records) == 2
    assert ("cleanup", {"预算": "100元"}, ()) in records
    assert ("cleanup", {}, ()) in records


async def test_connect_and_hangup_tasks_have_separate_inputs_even_with_no_turns():
    snapshots = []

    async def analyze(name, snapshot, dependencies):
        snapshots.append(snapshot)
        return Result(Intent((), True))

    rule = Rule("lifecycle", (Trigger(EventKind.CONNECTED), Trigger(EventKind.HANGUP)))
    call = CallScheduler("one", plan(rule), analyze)
    call.connect()
    call.connect()
    await asyncio.sleep(0)
    await call.close()
    assert len(snapshots) == 2
    assert snapshots[0] is not snapshots[1]
    assert all(s.turn == 0 and s.current is None for s in snapshots)


async def test_invalid_role_or_missing_recovery_ref_cannot_write_or_advance_dependencies():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append((snapshot.turn, name))
        if snapshot.turn == 1:
            return Result(CommunicationState(("错误归属",)))
        # 需要补提旧发言时必须显式指定来源。
        return Result(Needs((Change("预算", "150元"),)))

    call = CallScheduler("one", plan(
        Rule("needs", on_demand=True),
        Rule("intent", on_demand=True, depends_on=("needs",)),
    ), analyze)
    for n in (1, 2):
        reply = call.begin(str(n), "好")
        assert await reply.request(["intent", "needs"]) == [None, None]
        call.finish(str(n), interrupted=False)
    snapshot = call.begin("3", "继续").snapshot
    assert not snapshot.needs and not snapshot.signals
    assert set(snapshot.sources) == {"h1", "h2", "current"}
    assert calls == [(1, "needs"), (2, "needs")]
    await call.close()


@pytest.mark.parametrize("automatic", [True, False])
async def test_latest_transfers_unresolved_needs_across_running_and_queued_replacements(automatic):
    started, cancelled, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = []

    async def analyze(name, snapshot, dependencies):
        seen.append(snapshot)
        if snapshot.turn == 1:
            started.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                await release.wait()
                # 旧执行吞掉取消并返回有效结果，不能清除新认领或恢复旧值。
                return Result(Needs((Change("预算", "100元"), Change("旧结果", "无效"))))
        if snapshot.turn == 3:
            return Result(Needs((Change("带宽", "千兆", "h1"), Change("预算", None, "current"))))
        return Result(Needs(()))

    rule = Rule(
        "needs", (Trigger(EventKind.USER_TURN),) if automatic else (), on_demand=True,
        execution_policy=ExecutionPolicy.LATEST, result_scope="call", max_concurrency=1,
    )
    call = CallScheduler("test", plan(rule), analyze)
    try:
        async with asyncio.timeout(2):
            first = call.begin("m1", "预算100元，要千兆")
            if not automatic:
                one = asyncio.create_task(first.request(["needs"]))
            await started.wait()
            if automatic:
                call.finish("m1", interrupted=False)
            second = call.begin("m2", "改为150元")
            if not automatic:
                two = asyncio.create_task(second.request(["needs"]))
                assert await one == [None]
                call.finish("m1", interrupted=False)
            await cancelled.wait()
            if automatic:
                call.finish("m2", interrupted=False)
            third = call.begin("m3", "撤销预算限制")
            three = asyncio.create_task(third.request(["needs"]))
            if not automatic:
                assert await two == [None]
                call.finish("m2", interrupted=False)
            await asyncio.sleep(0)
            assert [s.turn for s in seen] == [1]
            release.set()
            assert (await three)[0] is not None
            assert [s.turn for s in seen] == [1, 3]
            assert [e.message.text for e in seen[-1].sources.values()] == [
                "预算100元，要千兆", "改为150元", "撤销预算限制",
            ]
            assert seen[-1].sources["h1"].turn == 1
            call.finish("m3", interrupted=False)
            next_turn = call.begin("m4", "继续")
            assert next_turn.snapshot.needs == {"带宽": "千兆"}
            assert not next_turn.snapshot.pending
    finally:
        release.set()
        await call.close()


async def test_timed_out_needs_remain_available_for_recovery_and_late_result_is_ignored():
    cancelled = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            cancelled.set()
            return Result(Needs((Change("旧结果", "无效"),)))

    rule = Rule("needs", on_demand=True, result_scope="call", execution_timeout_ms=20)
    call = CallScheduler("call", plan(rule), analyze)
    try:
        async with asyncio.timeout(1):
            first = call.begin("one", "要千兆")
            assert await first.request(["needs", "needs"]) == [None, None]
            call.finish("one", interrupted=False)
            await cancelled.wait()
            await call.wait_settled()
            snapshot = call.begin("two", "好").snapshot
            assert snapshot.sources["h1"].message.text == "要千兆"
            assert not snapshot.needs
    finally:
        await call.close()


async def test_cache_is_visible_only_after_playback_and_hits_do_not_consume_capacity_or_tokens():
    notices, calls = [], []
    started, release = asyncio.Event(), asyncio.Event()
    result = Intent(("私有判断",), False)
    history = (Message("assistant", "assistant", "私有问题"),)

    async def record(event):
        notices.append(event)

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if snapshot.current.text == "阻塞":
            started.set()
            await release.wait()
        return Result(result, 12, 6)

    rules = Plan({"intent": example().rules["intent"]}, SchedulePolicy(max_concurrent_tasks=1))
    call = CallScheduler("test", rules, analyze, events=RuntimeEvents("test", (record,)))
    try:
        async with asyncio.timeout(2):
            first = call.begin("a", "私有原话", history)
            assert await first.request(["intent", "intent"]) == [result, result]
            assert call.cache_size == 0
            call.finish("a", interrupted=False)
            assert call.cache_size == 1
            busy = call.begin("b", "阻塞")
            waiting = asyncio.create_task(busy.request(["intent"]))
            await started.wait()
            repeat = call.begin("c", "私有原话", history)
            assert await repeat.request(["intent", "intent"]) == [result, result]
            call.finish("c", interrupted=False)
            assert not waiting.done()
            assert calls == [1, 2]
            release.set()
            await waiting
            await asyncio.sleep(0)
            assert [e.kind for e in notices if e.turn == 1] == [
                "cache_miss", "agent_started", "agent_completed",
            ]
            hit, = [e for e in notices if e.turn == 3]
            assert hit.kind == "cache_hit" and hit.lookup_us >= 0
            assert hit.input_tokens is None and hit.output_tokens is None
            assert "私有" not in repr(notices)
    finally:
        release.set()
        await call.close()
    assert call.cache_size == 0


async def test_partial_playback_and_call_isolation_change_intent_lookup():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        return Result(Intent((snapshot.history[-1].text,), False))

    rules = plan(example().rules["intent"])
    one = CallScheduler("one", rules, analyze)
    two = CallScheduler("two", rules, analyze)
    try:
        for i, (call, heard) in enumerate([
            (one, "要取消吗？"), (one, "要取消"), (one, "要取消吗？"), (two, "要取消吗？"),
        ]):
            history = (Message(str(i), "assistant", heard),)
            reply = call.begin(f"m{i}", "好", history)
            assert await reply.request(["intent"]) == [Intent((heard,), False)]
            call.finish(f"m{i}", interrupted=False)
        assert calls == [1, 2, 1]
        assert (one.cache_size, two.cache_size) == (2, 1)
    finally:
        await asyncio.gather(one.close(), two.close())


@pytest.mark.parametrize("scenario", ["unused", "interrupted", "invalid", "timeout", "adopted"])
async def test_prefetch_cache_requires_success_adoption_and_playback(scenario):
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        if scenario == "invalid":
            return Result(Needs(()))
        if scenario == "timeout":
            await asyncio.Future()
        return Result(Intent(("确认",), False))

    rule = replace(example().rules["intent"], prefetch=True, execution_timeout_ms=20)
    call = CallScheduler("test", plan(rule), analyze)
    try:
        async with asyncio.timeout(1):
            reply = call.begin("a", "好")
            await call.wait_settled()
            if scenario != "unused":
                answer, = await reply.request(["intent"])
                assert (answer is None) == (scenario in ("invalid", "timeout"))
            assert call.cache_size == 0
            call.finish("a", interrupted=scenario == "interrupted")
            assert call.cache_size == (1 if scenario == "adopted" else 0)
            call.begin("b", "好")
            await call.wait_settled()
            assert calls == ([1] if scenario == "adopted" else [1, 2])
    finally:
        await call.close()


async def test_background_cache_write_after_playback_and_hit_reapplies_current_state():
    calls = []
    release = asyncio.Event()
    name = "communication_state"
    rule = Rule(
        name, (Trigger(EventKind.USER_TURN),), result_scope="call",
        cache=CachePolicy(True, ("utterance", "history", "previous_signals")),
    )

    async def analyze(name, snapshot, dependencies):
        calls.append(snapshot.turn)
        await release.wait()
        return Result(CommunicationState(() if snapshot.current.text == "恢复" else ("简短",)))

    call = CallScheduler("test", plan(rule), analyze)
    try:
        call.begin("a", "请简短")
        call.finish("a", interrupted=False)
        assert call.cache_size == 0
        release.set()
        await call.wait_settled()
        assert call.cache_size == 1
        second = call.begin("b", "恢复")
        assert second.snapshot.signals == ("简短",)
        call.finish("b", interrupted=False)
        await call.wait_settled()
        third = call.begin("c", "请简短")
        assert not third.snapshot.signals
        await call.wait_settled()
        call.finish("c", interrupted=False)
        assert calls == [1, 2]
        assert call.begin("d", "好").snapshot.signals == ("简短",)
    finally:
        await call.close()


async def test_dependency_is_resolved_before_lookup_and_changes_the_key():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append((name, snapshot.turn))
        if name == "parent":
            return Result(Intent(("保留" if snapshot.turn < 3 else "撤销",), False))
        return Result(dependencies["parent"])

    intent = replace(
        example().rules["intent"], depends_on=("parent",),
        cache=CachePolicy(True, ("utterance", "last_assistant_message", "dependencies")),
    )
    call = CallScheduler("test", plan(Rule("parent", on_demand=True), intent), analyze)
    try:
        for i, expected in enumerate(["保留", "保留", "撤销"], 1):
            reply = call.begin(str(i), "好")
            assert await reply.request(["intent"]) == [Intent((expected,), False)]
            call.finish(str(i), interrupted=False)
        assert calls == [
            ("parent", 1), ("intent", 1), ("parent", 2), ("parent", 3), ("intent", 3),
        ]
    finally:
        await call.close()


async def test_replaced_execution_protected_by_old_child_cannot_write_cache():
    release, started = asyncio.Event(), asyncio.Event()
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append((snapshot.turn, name))
        if name == "intent" and snapshot.turn == 1:
            started.set()
            await release.wait()
        return Result(Intent((str(snapshot.turn),), False))

    intent = replace(example().rules["intent"], execution_policy=ExecutionPolicy.LATEST)
    child = Rule("child", on_demand=True, depends_on=("intent",), result_scope="call")
    call = CallScheduler("test", plan(intent, child), analyze)
    try:
        async with asyncio.timeout(1):
            old = call.begin("a", "旧")
            waiting = asyncio.create_task(old.request(["child"]))
            await started.wait()
            newer = call.begin("b", "新")
            await newer.request(["intent"])
            call.finish("b", interrupted=False)
            release.set()
            assert await waiting == [Intent(("1",), False)]
            call.finish("a", interrupted=False)
            assert call.cache_size == 1
            again = call.begin("c", "旧")
            assert await again.request(["intent"]) == [Intent(("3",), False)]
            assert (3, "intent") in calls
    finally:
        release.set()
        await call.close()
