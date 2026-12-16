"""验证调度计划、会话生命周期和主智能体的实际模型输入。"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

from livekit import agents
from livekit.agents import llm
import pytest

from voice_agent.call_assistants import build_scheduler
from voice_agent.pipeline_factory import build_llm
from voice_agent.scheduling import AgentScheduler, CallEvent, Trigger
from voice_agent.speech_agent import SpeechAgent


async def test_five_triggers_and_timer_cleanup() -> None:
    events: list[CallEvent] = []
    ticking = asyncio.Event()
    stopped = asyncio.Event()

    async def record(event, inputs):
        events.append(event)
        if event.trigger == Trigger.TIMER:
            ticking.set()
            try:
                await asyncio.Future()
            finally:
                stopped.set()
        return event.trigger.value

    scheduler = AgentScheduler(
        {"record": record}, {trigger: (("record",),) for trigger in Trigger},
        every_turns=2, timer_seconds=0.01,
    )
    await scheduler.connect()
    try:
        await scheduler.connect()
        await asyncio.wait_for(ticking.wait(), timeout=1)
        await scheduler.user_turn("  ")
        await scheduler.user_turn("你好")
        await scheduler.user_turn("请继续")
    finally:
        await scheduler.aclose()
    await scheduler.aclose()
    assert stopped.is_set()
    assert await scheduler.user_turn("挂断后") == {}
    assert [(e.trigger, e.turn, e.text) for e in events] == [
        (Trigger.CONNECTED, 0, ""), (Trigger.TIMER, 0, ""),
        (Trigger.USER_TURN, 1, "你好"), (Trigger.USER_TURN, 2, "请继续"),
        (Trigger.ROUND, 2, "请继续"), (Trigger.HANGUP, 2, ""),
    ]


async def test_parallel_children_finish_before_next_stage_and_failures_are_isolated() -> None:
    barrier = asyncio.Barrier(2)
    snapshots = []

    async def parallel(event, inputs):
        await barrier.wait()
        snapshots.append(dict(inputs))
        return event.text

    async def combine(event, inputs):
        snapshots.append(dict(inputs))
        return "".join(inputs.values())

    scheduler = AgentScheduler(
        {"a": parallel, "b": parallel, "broken": AsyncMock(side_effect=ValueError), "c": combine},
        {Trigger.USER_TURN: (("a", "broken", "b"), ("c",))},
    )
    try:
        results = await asyncio.wait_for(scheduler.user_turn("a"), timeout=1)
        assert results == {"a": "a", "b": "a", "c": "aa"}
        assert snapshots == [{}, {}, {"a": "a", "b": "a"}]
    finally:
        await scheduler.aclose()


async def test_connected_and_timer_advice_is_used_only_on_next_turn() -> None:
    ticked = asyncio.Event()
    ticks = 0

    async def tick(event, inputs):
        nonlocal ticks
        ticks += 1
        if ticks == 1:
            return "定时建议"
        # 第二次开始说明第一次已收集完毕，暂停它以便验证建议只消费一次。
        ticked.set()
        await asyncio.Future()

    scheduler = AgentScheduler(
        {"hello": AsyncMock(return_value="接通建议"), "tick": tick},
        {Trigger.CONNECTED: (("hello",),), Trigger.TIMER: (("tick",),)},
        timer_seconds=0.02,
    )
    try:
        await scheduler.connect()
        await asyncio.wait_for(ticked.wait(), timeout=1)
        assert await scheduler.user_turn("第一次") == {"hello": "接通建议", "tick": "定时建议"}
        assert await scheduler.user_turn("第二次") == {}
    finally:
        await scheduler.aclose()


@pytest.mark.parametrize("plan", [(("missing",),), (("child",), ("child",)), ((),)])
def test_rejects_invalid_plan(plan) -> None:
    with pytest.raises(ValueError):
        AgentScheduler({"child": AsyncMock()}, {Trigger.USER_TURN: plan})


@pytest.mark.parametrize("options", [
    {"VOICE_AGENT_CHILD_MODE": "unknown"},
    {"VOICE_AGENT_TIMER_SECONDS": "nan"},
    {"VOICE_AGENT_EVERY_TURNS": "0"},
])
def test_rejects_invalid_worker_settings(options) -> None:
    with pytest.raises(ValueError):
        build_scheduler(options)


@pytest.mark.parametrize("mode", ["serial", "parallel"])
async def test_default_workers_are_scoped_to_each_call(mode) -> None:
    env = {"VOICE_AGENT_CHILD_MODE": mode, "VOICE_AGENT_EVERY_TURNS": "2"}
    first = build_scheduler(env)
    second = build_scheduler(env)
    try:
        assert list(await first.user_turn("没听清，也不方便接听")) == ["availability", "clarity"]
        assert list(await first.user_turn("好的")) == ["recap"]
        assert await second.user_turn("好的") == {}
    finally:
        await first.aclose()
        await second.aclose()


async def test_livekit_uses_advice_without_persisting_it(monkeypatch) -> None:
    requests = []
    worker = AsyncMock(side_effect=["只在首轮使用", None])
    hangup = AsyncMock(return_value=None)
    scheduler = AgentScheduler(
        {"child": worker, "end": hangup},
        {Trigger.USER_TURN: (("child",),), Trigger.HANGUP: (("end",),)},
    )

    async def model(agent, chat_ctx, tools, model_settings):
        requests.append([item.text_content for item in chat_ctx.items if isinstance(item, llm.ChatMessage)])
        yield "好的。"

    monkeypatch.setattr(agents.Agent.default, "llm_node", staticmethod(model))
    session = agents.AgentSession(llm=build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"}))
    agent = SpeechAgent(instructions="接线员", scheduler=scheduler)
    try:
        await session.start(agent=agent)
        await scheduler.connect()
        greeting = session.say("您好。")
        await asyncio.wait_for(greeting.wait_for_playout(), timeout=2)
        assert greeting.exception() is None
        worker.assert_not_awaited()
        for text in ("请帮忙", "谢谢"):
            handle = session.generate_reply(user_input=text)
            await asyncio.wait_for(handle.wait_for_playout(), timeout=2)
            assert handle.exception() is None
        assert requests[0][-1] == "请帮忙"
        assert "只在首轮使用" in requests[0][-2]
        assert "只在首轮使用" not in str(requests[1])
        assert "只在首轮使用" not in str(session.history.items)
        assert [call.args[0].turn for call in worker.await_args_list] == [1, 2]
    finally:
        await session.aclose()
    hangup.assert_awaited_once()


async def test_repeated_inference_and_tool_followup_do_not_advance_turn(monkeypatch) -> None:
    scheduler = AgentScheduler({}, {})
    turn = AsyncMock(return_value={})
    monkeypatch.setattr(scheduler, "user_turn", turn)
    agent = SpeechAgent(instructions="test", scheduler=scheduler)

    async def model(*args):
        yield "好的。"

    monkeypatch.setattr(agents.Agent.default, "llm_node", staticmethod(model))
    ctx = llm.ChatContext.empty()
    ctx.add_message(role="user", content="查询")
    for _ in range(2):
        assert [s async for s in agent.llm_node(ctx, [], agents.ModelSettings())] == ["好的。"]
    ctx.items.append(llm.FunctionCallOutput(call_id="test", output="已处理", is_error=False))
    ctx.add_message(role="system", content="继续")
    assert [s async for s in agent.llm_node(ctx, [], agents.ModelSettings())] == ["好的。"]
    turn.assert_awaited_once_with("查询")
