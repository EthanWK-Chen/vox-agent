import asyncio

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.domain.conversation.memory import Change, Needs
from voice_agent.domain.scheduling.plan import Plan, Rule


async def test_no_observers_no_consumer_and_close_ignores_late_publication():
    events = RuntimeEvents("call", capacity=1)
    before = asyncio.all_tasks()
    for index in range(20):
        events.interrupted(str(index), index)
    assert events.dropped == 0
    assert asyncio.all_tasks() == before
    await events.close()
    events.interrupted("late", 0)
    assert asyncio.all_tasks() == before


async def test_full_queue_cannot_hold_up_dispatch_commit_or_cleanup():
    observing = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked(event):
        observing.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async def analyze(name, snapshot, dependencies):
        return Result(Needs((Change("预算", "150元"),)))

    events = RuntimeEvents("call", (blocked,), capacity=1)
    call = CallScheduler(
        "call", Plan({"needs": Rule("needs", on_demand=True)}), analyze, events=events,
    )
    events.interrupted("greeting", 0)
    async with asyncio.timeout(1):
        await observing.wait()
        reply = call.begin("m1", "预算150元")
        await reply.request(["needs", "needs"])
        call.finish("m1", interrupted=False)
        assert call.begin("m2", "好").snapshot.needs == {"预算": "150元"}
        assert events.dropped == 1
        await call.close()
    assert cancelled.is_set()


async def test_observer_exception_is_isolated_and_failure_events_exclude_model_text():
    observed = []
    received = asyncio.Event()

    async def broken(event):
        raise RuntimeError("observer failed")

    async def record(event):
        observed.append(event)
        if event.kind == "agent_failed":
            received.set()

    async def analyze(name, snapshot, dependencies):
        raise ValueError(snapshot.current.text)

    events = RuntimeEvents("call", (broken, record))
    call = CallScheduler(
        "call", Plan({"intent": Rule("intent", on_demand=True)}), analyze, events=events,
    )
    reply = call.begin("m1", "private message")
    assert await reply.request(["intent", "intent"]) == [None, None]
    await asyncio.wait_for(received.wait(), 1)
    await call.close()
    assert [notice.kind for notice in observed] == ["agent_started", "agent_failed"]
    assert observed[0].task_id == observed[1].task_id
    assert observed[1].error == "ValueError"
    assert "private message" not in repr(observed)
