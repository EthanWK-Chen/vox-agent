import asyncio
from collections import Counter

import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.domain.conversation.memory import (
    Change, CommunicationState, Intent, Needs,
)
from voice_agent.domain.scheduling.plan import EventKind, Plan, Rule, Trigger


def example():
    return load_schedule("scheduling.example.yaml").plan


def plan(*rules):
    return Plan({rule.name: rule for rule in rules})


async def unused(*args):
    raise AssertionError("unexpected analysis")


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
    assert Counter(calls) == Counter([
        ("needs", 1), ("needs", 2), ("needs", 3), ("intent", 3), ("communication_state", 3),
    ])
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
        "agent_started": 2, "agent_completed": 1, "speech_interrupted": 1,
    }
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
