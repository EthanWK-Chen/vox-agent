import asyncio

import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.dag import DagRun
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.domain.conversation.memory import CallMemory, Intent, Message
from voice_agent.domain.scheduling.plan import Plan, Rule


def build_run(analyze, *, turn=1, receive=lambda *_: None):
    rules = [
        Rule("d", depends_on=("a", "b")),
        Rule("c", depends_on=("a",)),
        Rule("b"),
        Rule("a"),
    ]
    snapshot = CallMemory().snapshot(turn, Message(str(turn), "user", "好"))
    return DagRun(
        turn, snapshot, Plan({r.name: r for r in rules}), analyze, RuntimeEvents("test"), receive,
    )


@pytest.mark.parametrize("failure", [True, False])
async def test_successor_waits_only_for_its_own_dependencies(failure):
    started = {name: asyncio.Event() for name in "abcd"}
    release = {name: asyncio.Event() for name in "ab"}
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append((name, dict(dependencies)))
        started[name].set()
        if name in release:
            await release[name].wait()
        if failure and name == "b":
            raise RuntimeError("unavailable")
        return Result(Intent((name,), False))

    run = build_run(analyze)
    run.submit("d")
    c = run.submit("c")
    assert run.submit("c") is c
    async with asyncio.timeout(1):
        await asyncio.gather(started["a"].wait(), started["b"].wait())
        assert not started["c"].is_set()
        release["a"].set()
        await started["c"].wait()
        assert not started["d"].is_set()
        assert await run.wait("c") == Intent(("c",), False)
        release["b"].set()
        await run.join()
    assert [name for name, _ in calls].count("a") == 1
    assert dict(calls)["c"] == {"a": Intent(("a",), False)}
    if failure:
        assert not started["d"].is_set()
        assert await run.wait("d") is None
    else:
        assert dict(calls)["d"] == {"a": Intent(("a",), False), "b": Intent(("b",), False)}


@pytest.mark.parametrize("failure", [True, False])
async def test_cancelling_one_waiter_does_not_cancel_shared_work_or_retry(failure):
    started = asyncio.Event()
    release = asyncio.Event()
    calls = []
    results = []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        started.set()
        await release.wait()
        if failure:
            raise ValueError("invalid output")
        return Result(Intent(("接受",), False))

    run = build_run(analyze, receive=lambda *args: results.append(args))
    first = run.submit("a")
    cancelled = asyncio.create_task(run.wait("a"))
    other = asyncio.create_task(run.wait("a"))
    await asyncio.wait_for(started.wait(), 1)
    cancelled.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cancelled
    release.set()
    expected = None if failure else Intent(("接受",), False)
    assert await other == expected
    assert run.submit("a") is first
    assert await run.wait("a") == expected
    assert results == [("a", expected)]
    assert calls == ["a"]


async def test_identical_text_in_different_turns_does_not_reuse_predecessor_data():
    async def analyze(name, snapshot, dependencies):
        if name == "a":
            return Result(Intent((str(snapshot.turn),), False))
        return Result(dependencies["a"])

    first, later = build_run(analyze), build_run(analyze, turn=2)
    first.submit("c")
    later.submit("c")
    assert await first.wait("c") == Intent(("1",), False)
    assert await later.wait("c") == Intent(("2",), False)


@pytest.mark.parametrize("independent", [True, False])
async def test_known_failure_skips_child_and_only_releases_unused_parent(independent):
    release = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        if name == "a":
            await release.wait()
        if name == "b":
            raise ValueError("unavailable")
        return Result(Intent((name,), False))

    run = build_run(analyze)
    if independent:
        run.submit("a")
    run.submit("d")
    try:
        assert await asyncio.wait_for(run.wait("d"), 0.2) is None
        if independent:
            assert not run.submit("a").done()
        else:
            assert run.execution("a").reason == "unused"
    finally:
        release.set()
        await run.join()
