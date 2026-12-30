import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from livekit import agents
from livekit.agents import llm
from livekit.plugins.aliyun.utils import to_chat_ctx
import pytest

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.orders import OrderQueries
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.domain.conversation.memory import CommunicationState, Intent, Needs
from voice_agent.domain.conversation.order import CLARIFY, LOOKUP, NOT_QUERIED, OrderStatus, order_answer
from voice_agent.domain.scheduling.plan import EventKind, Plan, Rule, SchedulePolicy, Trigger
from voice_agent.interfaces.livekit.scheduled_reply import ScheduledReplies


def begin(scheduler, *, previous_answer=None, utterance="今天没空"):
    replies = ScheduledReplies(scheduler)
    ctx = llm.ChatContext()
    ctx.add_message(role="system", content="测试")
    if previous_answer:
        ctx.add_message(role="assistant", content=previous_answer)
    message = llm.ChatMessage(id="m1", role="user", content=[utterance])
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


def order_chunk(arguments, *, mixed=False):
    calls = [llm.FunctionToolCall(name=LOOKUP, call_id="order", arguments=arguments)]
    if mixed:
        calls.extend(tool_batch().delta.tool_calls)
    return llm.ChatChunk(id="order", delta=llm.ChoiceDelta(tool_calls=calls, content="内部说明"))


@pytest.mark.parametrize("arguments", [
    "{}", "[]", "null", "broken", '{"order_id":1001}', '{"order_id":"1002"}',
    '{"order_id":"1002","order_id":"1001"}', '{"order_id":"1001","status":"shipped"}',
])
async def test_order_parameters_require_exact_evidence(arguments):
    lookup = AsyncMock()
    scheduler = CallScheduler("test", Plan({}), AsyncMock(), orders=OrderQueries(lookup))
    replies, ctx, _ = begin(scheduler, utterance="请查演示订单1001")

    async def stream(context, tools, settings):
        yield order_chunk(arguments)
        yield "已发货。"

    try:
        assert [part async for part in replies.generate(ctx, stream)] == [CLARIFY]
        lookup.assert_not_awaited()
    finally:
        await scheduler.close()


@pytest.mark.parametrize("utterance, selected, expected", [
    ("请查一下演示订单。1002。", "1002", order_answer(OrderStatus.PACKING)),
    ("请查一下演示订单。1002。", "1003", CLARIFY),
    ("请查一下演示订单。10。02。", "1002", CLARIFY),
])
async def test_order_asr_pause_preserves_transcript_and_checks_tool_argument(utterance, selected, expected):
    lookup = AsyncMock(return_value=OrderStatus.PACKING)
    scheduler = CallScheduler("test", Plan({}), AsyncMock(), orders=OrderQueries(lookup))
    replies, ctx, _ = begin(scheduler, utterance=utterance)

    async def stream(context, tools, settings):
        assert context.items[-1].text_content == utterance
        yield order_chunk(f'{{"order_id":"{selected}"}}')

    try:
        assert [part async for part in replies.generate(ctx, stream)] == [expected]
        if expected == CLARIFY:
            lookup.assert_not_awaited()
        else:
            lookup.assert_awaited_once_with("1002")
    finally:
        await scheduler.close()


async def test_mixed_call_keeps_analysis_ids_and_never_queries_orders():
    lookup = AsyncMock()
    requests = []

    async def analyze(name, *_):
        return Result(Intent((), True) if name == "intent" else CommunicationState(None))

    scheduler = CallScheduler("test", load_schedule("scheduling.example.yaml").plan,
                              analyze, orders=OrderQueries(lookup))
    replies, ctx, _ = begin(scheduler, utterance="请查演示订单1001")

    async def stream(context, tools, settings):
        requests.append(context)
        if tools:
            yield order_chunk('{"order_id":"1001"}', mixed=True)
        else:
            yield "这笔演示订单已发货。"

    try:
        answer = "".join([part async for part in replies.generate(ctx, stream)])
        assert "尚未查询" in answer
        lookup.assert_not_awaited()
        assert len(requests) == 2
        outputs = [item for item in requests[-1].items if isinstance(item, llm.FunctionCallOutput)]
        assert [item.call_id for item in outputs] == ["order", "first", "second"]
        assert outputs[0].is_error and "未执行" in outputs[0].output
        assert not any(item.is_error for item in outputs[1:])
    finally:
        await scheduler.close()


async def test_demo_can_finish_without_waiting_for_automatic_needs():
    started = asyncio.Event()

    async def analyze(*_):
        started.set()
        await asyncio.Future()

    async def lookup(key):
        await started.wait()
        return OrderStatus.NOT_FOUND

    scheduler = CallScheduler("test", load_schedule("scheduling.example.yaml").plan,
                              analyze, orders=OrderQueries(lookup))
    replies, ctx, handle = begin(scheduler, utterance="请查演示订单9001")

    async def stream(context, tools, settings):
        yield order_chunk('{"order_id":"9001"}')

    try:
        async with asyncio.timeout(1):
            assert [x async for x in replies.generate(ctx, stream)] == [order_answer(OrderStatus.NOT_FOUND)]
            handle.add_done_callback.call_args.args[0](handle)
    finally:
        await scheduler.close()
    assert scheduler.summary["batches"] == scheduler.summary["direct_answers"] == 0
    assert scheduler.summary["main"]["requests"] == scheduler.summary["sub"]["requests"] == 1


@pytest.mark.parametrize("text, expected", [
    ("帮我查一下演示订单", CLARIFY), ("查演示订单1001", NOT_QUERIED)
])
async def test_tool_free_draft_cannot_claim_a_query_result(text, expected):
    lookup = AsyncMock()
    scheduler = CallScheduler("test", Plan({}), AsyncMock(), orders=OrderQueries(lookup))
    replies, ctx, _ = begin(scheduler, utterance=text)

    async def stream(context, tools, settings):
        for chunk in ("好的，", "这笔演示订单", "已发货。"):
            yield chunk

    try:
        assert [part async for part in replies.generate(ctx, stream)] == [expected]
        lookup.assert_not_awaited()
    finally:
        await scheduler.close()


async def test_streamed_private_request_is_never_delivered_to_speech():
    scheduler = CallScheduler("call", Plan({}), AsyncMock())
    replies, ctx, _ = begin(scheduler, utterance="我想办宽带")

    async def stream(context, tools, settings):
        for char in "能给我验证码吗？错误尾句。":
            yield llm.ChatChunk(id="text", delta=llm.ChoiceDelta(content=char))

    try:
        assert [x async for x in replies.generate(ctx, stream)] == ["我无法代查业务，您可以通过官方渠道核实。"]
    finally:
        await scheduler.close()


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
        assert "不得编造事实" not in wire[0]["content"]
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


def request_tools(*names):
    return llm.ChatChunk(id="selection", delta=llm.ChoiceDelta(tool_calls=[
        llm.FunctionToolCall(name=name, call_id=f"request-{i}", arguments="{}")
        for i, name in enumerate(names)
    ]))


class BatchClock:
    now = 0.0

    def __call__(self):
        return self.now

    async def wait(self, pending, remaining):
        await asyncio.sleep(0)
        if not any(task.done() for task in pending):
            self.now += remaining


@pytest.mark.parametrize(("slow", "expected"), [
    ({"intent"}, ["通用备用", "意图备用"]),
    ({"communication_state"}, []),
    ({"communication_state", "intent"}, ["通用备用", "沟通备用", "意图备用"]),
])
async def test_resume_selects_backup_prompts_in_request_order_and_preserves_context(slow, expected):
    clock = BatchClock()
    requests = []
    calls = []
    rules = {
        "intent": Rule("intent", on_demand=True, required=True, backup_prompt="意图备用"),
        "communication_state": Rule(
            "communication_state", on_demand=True, result_scope="call", backup_prompt="沟通备用",
        ),
    }
    plan = Plan(rules, SchedulePolicy(backup_prompt="通用备用"))

    async def analyze(name, snapshot, dependencies):
        if snapshot.turn == 1:
            return Result(CommunicationState(("已确认的偏好",)))
        calls.append(name)
        if name in slow:
            await asyncio.Future()
        if name == "intent":
            return Result(Intent(("稍后再聊",), False))
        return Result(CommunicationState(("赶时间",)))

    scheduler = CallScheduler("test", plan, analyze, clock=clock, wait=clock.wait)

    async def stream(context, tools, settings):
        requests.append((to_chat_ctx(context, "test"), tools, settings.tool_choice, clock()))
        if tools:
            yield request_tools("communication_state", "intent", "communication_state")
            yield "内部工具说明"
        else:
            yield request_tools("intent")
            yield "好的，"
            yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content="您什么时候方便？"))

    try:
        prior = scheduler.begin("m0", "请简短")
        await prior.request(["communication_state"])
        scheduler.finish("m0", interrupted=False)
        replies, ctx, _ = begin(scheduler, previous_answer="上轮已播内容")
        original = to_chat_ctx(ctx, "test")
        response = replies.generate(ctx, stream)
        assert await anext(response) == "好的，"
        assert [part async for part in response] == ["您什么时候方便？"]
        assert to_chat_ctx(ctx, "test") == original
        assert calls == ["communication_state", "intent"]
        (initial, tools, choice, start), (wire, disabled, resumed_choice, end) = requests
        assert end - start == 0.5
        assert len(tools) == 2 and choice == "auto"
        assert disabled == [] and not agents.utils.is_given(resumed_choice)
        assert "备用" not in repr(initial)
        assert "已确认的偏好" in repr(initial[1:])
        assert "上轮已播内容" in repr(initial[1:])
        assert wire[1:-5] == initial[1:]
        assert wire[-1]["role"] == "user" and wire[-1]["content"].endswith("今天没空")
        assert "备用" not in repr(wire[1:])
        system = wire[0]["content"]
        assert system.startswith("测试") and "无权办理" in system
        assert "今天没空" not in system and "赶时间" not in system and "稍后再聊" not in system
        assert "同批调用" not in system
        assert [line for line in system.splitlines() if line.endswith("备用")] == expected
        if expected:
            assert "代替客户授权" in system
            assert "问号结尾" not in system and "说明讲法" not in repr(wire)
        ids = ["request-0", "request-1", "request-2"]
        assert [item["id"] for item in wire[-5]["tool_calls"]] == ids
        outputs = wire[-4:-1]
        assert [item["tool_call_id"] for item in outputs] == ids
        assert outputs[0]["content"] == outputs[2]["content"]
        for item, name, answer in zip(outputs[:2], calls, ["赶时间", "稍后再聊"], strict=True):
            assert ("分析不可用" if name in slow else answer) in item["content"]
    finally:
        await scheduler.close()


@pytest.mark.parametrize("indirect", [True, False])
async def test_rejected_critical_tool_or_parent_resumes_immediately_with_generic_prompt(indirect):
    clock = BatchClock()
    rules = {
        "needs": Rule("needs", (Trigger(EventKind.USER_TURN),), result_scope="call"),
        "communication_state": Rule("communication_state", on_demand=True, backup_prompt="前置备用"),
        "intent": Rule("intent", on_demand=True, required=True,
                       depends_on=("communication_state",) if indirect else ()),
    }
    plan = Plan(rules, SchedulePolicy(max_concurrent_tasks=1, backup_prompt="通用备用"))

    async def analyze(*args):
        await asyncio.Future()

    scheduler = CallScheduler("test", plan, analyze, clock=clock, wait=clock.wait)
    replies, ctx, _ = begin(scheduler)
    ctx.items.pop(0)

    async def stream(context, tools, settings):
        if tools:
            yield request_tools("intent")
        else:
            assert clock() == 0
            system = context.messages()[0].text_content
            assert system.count("通用备用") == 1
            assert "前置备用" not in system and "问号结尾" not in system
            yield "您想确认哪项业务？"

    try:
        assert [part async for part in replies.generate(ctx, stream)] == ["您想确认哪项业务？"]
        assert len(ctx.items) == 1 and ctx.items[0].role == "user"
    finally:
        await scheduler.close()


@pytest.mark.parametrize("stop", ["interrupted", "done", "detach", "hangup"])
async def test_stale_fallback_stream_drops_remaining_text_and_closes(stop):
    clock = BatchClock()
    closed = asyncio.Event()
    plan = Plan({"intent": Rule("intent", on_demand=True)})

    async def analyze(*args):
        await asyncio.Future()

    scheduler = CallScheduler("test", plan, analyze, clock=clock, wait=clock.wait)
    replies, ctx, handle = begin(scheduler)

    async def stream(context, tools, settings):
        if tools:
            yield request_tools("intent")
        else:
            assert plan.policy.backup_prompt in context.messages()[0].text_content
            try:
                yield "好的，"
                yield "过期片段"
            finally:
                closed.set()

    try:
        response = replies.generate(ctx, stream)
        assert await anext(response) == "好的，"
        if stop == "interrupted":
            handle.interrupted = True
        elif stop == "done":
            handle.done.return_value = True
        elif stop == "detach":
            replies.detach()
        else:
            await scheduler.close()
        with pytest.raises(asyncio.CancelledError):
            await anext(response)
        assert closed.is_set()
        assert len(ctx.items) == 2
    finally:
        await scheduler.close()


async def test_interruption_at_deadline_prevents_second_model_request():
    clock = BatchClock()
    requests = []

    async def analyze(*args):
        await asyncio.Future()

    async def wait(pending, remaining):
        await clock.wait(pending, remaining)
        handle.interrupted = True

    async def stream(context, tools, settings):
        requests.append(context)
        yield request_tools("intent")

    plan = Plan({"intent": Rule("intent", on_demand=True)})
    scheduler = CallScheduler("test", plan, analyze, clock=clock, wait=wait)
    replies, ctx, handle = begin(scheduler)
    try:
        with pytest.raises(asyncio.CancelledError):
            await anext(replies.generate(ctx, stream))
        assert len(requests) == 1 and clock() == 0.5
    finally:
        await scheduler.close()


async def test_one_second_call_analysis_resumes_once_at_deadline_then_updates_next_turn():
    name = "communication_state"
    plan = load_schedule("scheduling.example.yaml").plan
    requests = []
    loop = asyncio.get_running_loop()

    async def analyze(role, snapshot, dependencies):
        if role == "needs":
            return Result(Needs(()))
        await asyncio.sleep(1)
        return Result(CommunicationState(("晚到的偏好",)))

    async def stream(context, tools, settings):
        requests.append((loop.time(), to_chat_ctx(context, "test")))
        if tools:
            yield request_tools(name)
        else:
            yield "我先说重点，可以吗？"

    scheduler = CallScheduler("test", plan, analyze)
    replies, ctx, handle = begin(scheduler)
    try:
        async with asyncio.timeout(3):
            assert [part async for part in replies.generate(ctx, stream)] == ["我先说重点，可以吗？"]
            (start, _), (resumed, wire) = requests
            assert 0.5 <= resumed - start <= 0.55
            assert plan.policy.backup_prompt in wire[0]["content"]
            assert plan.rules[name].backup_prompt in wire[0]["content"]
            assert plan.rules["intent"].backup_prompt not in wire[0]["content"]
            assert wire[-2]["content"] == "分析不可用"
            handle.add_done_callback.call_args.args[0](handle)
            await scheduler.wait_settled()
            assert scheduler.begin("m2", "好").snapshot.signals == ("晚到的偏好",)
            assert len(requests) == 2 and len(ctx.items) == 2
    finally:
        await scheduler.close()


@pytest.mark.parametrize("report_resume", [True, False])
async def test_each_stream_counts_once_including_repeated_or_missing_usage(report_resume):
    async def analyze(*args):
        return Result(Intent(("私有分析",), False), 7, 1)

    def usage(inputs, outputs):
        return llm.ChatChunk(id="usage", usage=llm.CompletionUsage(
            prompt_tokens=inputs, completion_tokens=outputs, total_tokens=inputs + outputs,
        ))

    async def stream(context, tools, settings):
        if tools:
            yield request_tools("intent", "intent")
            yield usage(10, 1)
            yield usage(10, 3)
        else:
            yield "私有回复"
            if report_resume:
                yield usage(25, 4)

    scheduler = CallScheduler("call", Plan({"intent": Rule("intent", on_demand=True)}), analyze)
    replies, ctx, handle = begin(scheduler)
    try:
        assert [part async for part in replies.generate(ctx, stream)] == ["私有回复"]
        handle.add_done_callback.call_args.args[0](handle)
    finally:
        await scheduler.close()
    summary = scheduler.summary
    assert summary["main"]["requests"] == 2 and summary["sub"]["requests"] == 1
    assert summary["main"]["input_tokens"] == (35 if report_resume else None)
    assert summary["main"]["output_tokens"] == (7 if report_resume else None)
    assert summary["main"]["known_output_tokens"] == (7 if report_resume else 3)
    assert summary["main"]["missing_input_tokens"] == (0 if report_resume else 1)
    assert summary["sub"]["input_tokens"] == 7
    assert "私有" not in repr(summary) and "今天没空" not in repr(summary)


@pytest.mark.parametrize("slow", ["intent", "communication_state"])
async def test_partial_timeout_preserves_clarification_and_time_constraint(slow):
    clock = BatchClock()
    selected = ("intent", "communication_state")
    rules = {name: Rule(name, on_demand=True, required=True) for name in selected}
    requests = []

    async def analyze(name, snapshot, dependencies):
        if name == slow:
            await asyncio.Future()
        if name == "intent":
            return Result(Intent((), True))
        return Result(CommunicationState(("半分钟",)))

    async def stream(context, tools, settings):
        requests.append(to_chat_ctx(context, "test"))
        if tools:
            yield request_tools(*selected)
        else:
            yield "取消续费后"
            yield "又恢复，如何操作？"
            yield "我来处理。"

    plan = Plan(rules, SchedulePolicy(backup_prompt="通用备用"))
    scheduler = CallScheduler("call", plan, analyze, clock=clock, wait=clock.wait)
    replies, ctx, _ = begin(scheduler, utterance="取消又别取消，我只有半分钟但不想漏掉内容")
    try:
        answer = "".join([part async for part in replies.generate(ctx, stream)])
        assert "简明" in answer and "保留还是取消" in answer
        assert "恢复" not in answer and "处理" not in answer
        assert len(requests) == 2
        system = requests[-1][0]["content"]
        assert all(word in system for word in ("通用备用", "请客户澄清", "限定时间"))
        results = repr(requests[-1][-3:-1])
        assert "分析不可用" in results
        assert ("半分钟" if slow == "intent" else "needs_clarification") in results
    finally:
        await scheduler.close()


@pytest.mark.parametrize("interrupted", [False, True])
async def test_pending_text_prevents_late_tool_and_never_flushes_after_interrupt(interrupted):
    scheduler = CallScheduler("call", Plan({"intent": Rule("intent", on_demand=True)}), AsyncMock())
    replies, ctx, handle = begin(scheduler, utterance="能查一下资格吗？")
    requests = []

    async def stream(context, tools, settings):
        requests.append(context)
        yield "请提供宽带账"
        yield request_tools("intent")
        handle.interrupted = interrupted
        if not interrupted:
            yield "号。"
            yield "后续正文。"
            yield llm.ChatChunk(id="usage", usage=llm.CompletionUsage(
                prompt_tokens=10, completion_tokens=9, total_tokens=19,
            ))

    try:
        response = replies.generate(ctx, stream)
        if interrupted:
            with pytest.raises(asyncio.CancelledError):
                await anext(response)
        else:
            assert [part async for part in response] == ["我无法代查业务，您可以通过官方渠道核实。"]
        assert len(requests) == 1
        handle.add_done_callback.call_args.args[0](handle)
    finally:
        await scheduler.close()
    if not interrupted:
        assert scheduler.summary["main"]["output_tokens"] == 9


@pytest.mark.parametrize("select", [False, True])
async def test_ambiguous_request_is_checked_without_forcing_tool_selection(select):
    async def analyze(*args):
        return Result(Intent(("取消套餐",), False))

    scheduler = CallScheduler("call", Plan({"intent": Rule("intent", on_demand=True)}), analyze)
    replies, ctx, _ = begin(scheduler, utterance="不是换套餐的事，想取消昨天那个，原来的别停")
    requests = []

    async def stream(context, tools, settings):
        requests.append(context)
        if tools and select:
            yield request_tools("intent")
        else:
            yield "您想取消昨天办理的"
            yield "套餐吗？"

    try:
        answer = "".join([part async for part in replies.generate(ctx, stream)])
        assert "哪项业务" in answer and "套餐" not in answer
        assert len(requests) == 1 + int(select)
        if select:
            assert "请客户澄清" in requests[-1].messages()[0].text_content
    finally:
        await scheduler.close()


@pytest.mark.parametrize("select_communication", [True, False])
async def test_conflicting_actions_and_deadline_survive_missing_intent_tool(select_communication):
    calls, requests = [], []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        return Result(CommunicationState(("时间紧", "不能遗漏条款")))

    rules = {name: Rule(name, on_demand=True) for name in ("intent", "communication_state")}
    scheduler = CallScheduler("call", Plan(rules), analyze)
    replies, ctx, _ = begin(scheduler, utterance="那一项先办又先别办。我还有二十秒，重要条款又不能跳过。")

    async def stream(context, tools, settings):
        requests.append(context)
        if tools and select_communication:
            yield request_tools("communication_state")
        else:
            yield "按顺序逐项核对条款，"
            yield "确保不遗漏。"

    try:
        answer = "".join([part async for part in replies.generate(ctx, stream)])
        assert "简明" in answer and "哪项业务" in answer
        assert len(requests) == 1 + int(select_communication)
        assert calls == (["communication_state"] if select_communication else [])
        if select_communication:
            system = requests[-1].messages()[0].text_content
            assert "限定时间" in system and "请客户澄清" in system
            assert "只回应如何讲解" not in system
    finally:
        await scheduler.close()


async def test_stale_communication_result_cannot_override_new_pace_and_deadline():
    previous = "我会逐个提问，等您回答。"
    requests = []

    async def analyze(name, snapshot, dependencies):
        return Result(CommunicationState(("逐个提问", "等待回答")))

    rules = {"communication_state": Rule("communication_state", on_demand=True)}
    scheduler = CallScheduler("call", Plan(rules), analyze)
    replies, ctx, _ = begin(scheduler, previous_answer=previous,
                            utterance="时间紧又听不清，重点怎样才能听明白？")

    async def stream(context, tools, settings):
        requests.append(context)
        if tools:
            yield request_tools("communication_state")
        else:
            yield "已放慢语速，"
            yield "逐个提问，等您回答。"

    try:
        answer = "".join([part async for part in replies.generate(ctx, stream)])
        assert len(requests) == 2
        assert "慢讲重点" in answer and "逐个提问" not in answer
        assert "优先回应本轮新增要求" in requests[-1].messages()[0].text_content
        assert ctx.messages()[-2].text_content == previous
    finally:
        await scheduler.close()
