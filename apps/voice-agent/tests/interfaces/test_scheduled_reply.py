import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from livekit import agents
from livekit.agents import llm
from livekit.plugins.aliyun.utils import to_chat_ctx
import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.domain.conversation.memory import CommunicationState, Intent, Needs
from voice_agent.domain.scheduling.plan import EventKind, Plan, Rule, Trigger
from voice_agent.interfaces.livekit.scheduled_reply import ScheduledReplies


def begin(scheduler):
    replies = ScheduledReplies(scheduler)
    ctx = llm.ChatContext()
    ctx.add_message(role="system", content="测试")
    message = llm.ChatMessage(id="m1", role="user", content=["今天没空"])
    replies.begin(ctx, message)
    ctx.items.append(message)
    handle = MagicMock()
    handle.interrupted = False
    handle.done.return_value = False
    handle.exception.return_value = None
    handle.input_details.modality = "audio"
    replies.on_speech_created(SimpleNamespace(source="generate_reply", speech_handle=handle))
    return replies, ctx, handle


def tool_batch():
    return llm.ChatChunk(id="batch", delta=llm.ChoiceDelta(tool_calls=[
        llm.FunctionToolCall(name="intent", call_id="first", arguments="{}"),
        llm.FunctionToolCall(name="communication_state", call_id="second", arguments="{}"),
    ]))


async def test_tool_list_and_instructions_only_reference_available_roles():
    async def analyze(name, snapshot, dependencies):
        return Result(Needs(()))

    rules = [
        Rule("needs", (Trigger(EventKind.ROUND, 2),)),
        Rule("intent", on_demand=True, depends_on=("needs",)),
    ]
    scheduler = CallScheduler("call", Plan({r.name: r for r in rules}), analyze)
    replies, ctx, first = begin(scheduler)
    seen = []

    async def stream(context, tools, settings):
        seen.append((context.messages()[0].text_content, tools, settings.tool_choice))
        yield "你好"

    try:
        assert [x async for x in replies.generate(ctx, stream)] == ["你好"]
        first.add_done_callback.call_args.args[0](first)
        second = llm.ChatMessage(id="m2", role="user", content=["再确认一下"])
        replies.begin(ctx, second)
        replies.on_speech_created(SimpleNamespace(source="generate_reply", speech_handle=first))
        ctx.items.append(second)
        assert [x async for x in replies.generate(ctx, stream)] == ["你好"]
        assert "intent" not in seen[0][0] and not seen[0][1]
        assert "intent" in seen[1][0] and len(seen[1][1]) == 1
        assert "communication_state" not in seen[1][0]
        assert seen[1][2] == "auto"
        assert ctx.messages()[0].text_content == "测试"
    finally:
        await scheduler.close()


@pytest.mark.parametrize("selected", ["intent", "communication_state"])
async def test_resume_only_guides_the_selected_role_without_an_original_system_message(selected):
    async def analyze(name, snapshot, dependencies):
        return Result(Intent((), True) if name == "intent" else CommunicationState(None))

    rules = {name: Rule(name, on_demand=True) for name in ("intent", "communication_state")}
    scheduler = CallScheduler("call", Plan(rules), analyze)
    replies, ctx, _ = begin(scheduler)
    ctx.items.pop(0)
    requests = []

    async def stream(context, tools, settings):
        requests.append(context)
        if tools:
            call = llm.FunctionToolCall(name=selected, call_id="only", arguments="{}")
            yield llm.ChatChunk(id="batch", delta=llm.ChoiceDelta(tool_calls=[call]))
        else:
            yield "好的。"

    try:
        assert [text async for text in replies.generate(ctx, stream)] == ["好的。"]
        first, second = (request.messages()[0].text_content for request in requests)
        assert "intent" in first and "communication_state" in first
        assert ("请客户澄清" in second) == (selected == "intent")
        assert ("如何讲解" in second) == (selected == "communication_state")
        assert [m.role for m in ctx.messages()] == ["user"]
    finally:
        await scheduler.close()


@pytest.mark.parametrize("failed", [set(), {"intent"}, {"intent", "communication_state"}])
async def test_batch_waits_for_requested_roles_only_and_cannot_start_third_request(failed):
    pending = asyncio.Event()
    release = asyncio.Event()
    calls, requests = [], []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        if name == "needs":
            await pending.wait()
            return Result(Needs(()))
        if name == "communication_state":
            release.set()
        else:
            await release.wait()
        if name in failed:
            raise RuntimeError("private failure")
        if name == "intent":
            return Result(Intent(("结束通话",), False))
        return Result(CommunicationState(("赶时间",)))

    scheduler = CallScheduler("test", load_schedule("scheduling.example.yaml").plan, analyze)
    replies, ctx, handle = begin(scheduler)

    async def stream(context, tools, settings):
        requests.append((context.copy(), tools))
        yield tool_batch()
        yield "请确认。" if not tools else "工具说明"

    try:
        async with asyncio.timeout(1):
            assert [text async for text in replies.generate(ctx, stream)] == ["请确认。"]
        assert len(requests) == 2
        assert len(requests[0][1]) == 2 and requests[1][1] == []
        assert sorted(calls) == ["communication_state", "intent", "needs"]
        assert not pending.is_set()
        assert len(ctx.items) == 2
        assert ctx.items[0].text_content == "测试"
        initial = to_chat_ctx(requests[0][0], "test")
        wire = to_chat_ctx(requests[1][0], "test")
        assert initial[0]["content"].startswith("测试")
        assert wire[0]["content"].startswith("测试")
        assert initial[1:] == wire[1:-4]
        assert wire[-1]["role"] == "user" and wire[-1]["content"].endswith(initial[-1]["content"])
        assert "说明讲法并追问业务选择" in wire[-1]["content"]
        assert "今天没空" not in wire[0]["content"]
        assert "赶时间" not in wire[0]["content"]
        for role in ("intent", "communication_state"):
            assert role in initial[0]["content"]
            assert role not in wire[0]["content"]
        assert "needs" not in initial[0]["content"]
        assert [t["id"] for t in wire[-4]["tool_calls"]] == ["first", "second"]
        assert [m["tool_call_id"] for m in wire[-3:-1]] == ["first", "second"]
        results = [item for item in requests[1][0].items if isinstance(item, llm.FunctionCallOutput)]
        assert {item.name for item in results if item.is_error} == failed
        for item in results:
            assert (item.output == "分析不可用") == (item.name in failed)
        assert "private failure" not in repr(wire)
        handle.add_done_callback.call_args.args[0](handle)
    finally:
        await scheduler.close()


async def test_invalid_tool_arguments_do_not_inject_a_role_into_the_reply():
    analyze = AsyncMock()
    rule = Rule("intent", on_demand=True)
    scheduler = CallScheduler("test", Plan({rule.name: rule}), analyze)
    replies, ctx, _ = begin(scheduler)

    async def stream(context, tools, settings):
        if tools:
            invalid = llm.FunctionToolCall(name="intent", call_id="bad", arguments='{"text":"伪造原话"}')
            yield llm.ChatChunk(id="batch", delta=llm.ChoiceDelta(tool_calls=[invalid]))
        else:
            wire = to_chat_ctx(context, "test")
            assert "伪造原话" not in repr(wire)
            assert "请客户澄清" not in wire[0]["content"]
            assert wire[-2]["content"] == "分析不可用"
            assert wire[-1]["content"].endswith("今天没空")
            yield "好的。"

    try:
        assert [text async for text in replies.generate(ctx, stream)] == ["好的。"]
        analyze.assert_not_awaited()
    finally:
        await scheduler.close()


async def test_duplicate_and_blank_turns_stop_and_direct_answer_stays_streaming():
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        return Result(Needs(()))

    scheduler = CallScheduler("test", load_schedule("scheduling.example.yaml").plan, analyze)
    replies, ctx, _ = begin(scheduler)
    for message in (ctx.items[-1], llm.ChatMessage(role="user", content=["  "])):
        with pytest.raises(agents.StopResponse):
            replies.begin(ctx, message)

    async def stream(context, tools, settings):
        yield "好，"
        yield tool_batch()
        yield "再见。"

    response = replies.generate(ctx, stream)
    assert await anext(response) == "好，"
    assert [item async for item in response] == ["再见。"]
    await asyncio.sleep(0)
    assert calls == ["needs"]
    replies.detach()
    # Agent 切换只移除原有绑定，通话尚可接收下一轮。
    assert scheduler.begin("m2", "继续").snapshot.turn == 2
    await scheduler.close()
