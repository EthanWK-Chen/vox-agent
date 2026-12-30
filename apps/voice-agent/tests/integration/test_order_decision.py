"""从主模型分片到实际日志，验证模拟查单的交付和诊断相互独立。"""

import asyncio
from dataclasses import asdict
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from livekit.agents import llm
from livekit.plugins.aliyun.utils import to_chat_ctx
import pytest

from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.orders import OrderQueries
from voice_agent.domain.conversation.order import CLARIFY, LOOKUP, NOT_QUERIED, OrderStatus, order_answer
from voice_agent.domain.scheduling.plan import Plan
from voice_agent.infrastructure.observability.telemetry import log_runtime_event
from voice_agent.interfaces.livekit.scheduled_reply import ScheduledReplies


def tool(name=LOOKUP, arguments='{"order_id":"1003"}'):
    return llm.FunctionToolCall(name=name, call_id="secret-call-id", arguments=arguments)


def chunk(*calls, content=None):
    return llm.ChatChunk(id="private", delta=llm.ChoiceDelta(tool_calls=list(calls), content=content))


class Demo:
    def __init__(self, enabled=True):
        self.observed = asyncio.Queue()
        self.requests = []
        self.lookup = AsyncMock(return_value=OrderStatus.PACKING)
        self.ctx = llm.ChatContext()
        self.ctx.add_message(role="system", content="私有系统话术")
        self.scheduler = CallScheduler(
            "job-test", Plan({}), AsyncMock(), orders=OrderQueries(self.lookup) if enabled else None,
            events=RuntimeEvents("job-test", (self.record,)),
        )
        self.replies = ScheduledReplies(self.scheduler)

    async def record(self, event):
        if event.kind == "order_decision":
            await log_runtime_event(event)
            self.observed.put_nowait(event)

    async def decision(self):
        return (await asyncio.wait_for(self.observed.get(), 2)).decision

    async def say(self, text, *responses):
        message = llm.ChatMessage(role="user", content=[text])
        self.replies.begin(self.ctx, message)
        self.ctx.items.append(message)
        handle = MagicMock()
        handle.interrupted = False
        handle.done.return_value = False
        handle.exception.return_value = None
        handle.input_details.modality = "audio"
        self.replies.on_speech_created(SimpleNamespace(source="generate_reply", speech_handle=handle))
        steps = iter(responses)

        async def stream(context, tools, settings):
            self.requests.append(to_chat_ctx(context, None))
            if tools:
                assert settings.tool_choice == "auto"
            for item in next(steps):
                if isinstance(item, BaseException):
                    raise item
                yield item

        try:
            answer = "".join([part async for part in self.replies.generate(self.ctx, stream)])
            self.ctx.add_message(role="assistant", content=answer)
            return answer
        finally:
            handle.add_done_callback.call_args.args[0](handle)


@pytest.fixture
async def demo(caplog):
    caplog.set_level(logging.INFO)
    call = Demo()
    try:
        yield call
    finally:
        await call.scheduler.close()


async def test_repeat_lookup_replay_and_log_redaction(demo, caplog):
    # 前四轮建立历史，第 5、7 轮模型直答，第 6 轮仅补报单号。
    for _ in range(4):
        assert await demo.say("你好", ["您好"]) == "您好"
        assert (await demo.decision()).action == "reply"
    query = "请查一下演示订单1003。"
    draft = "之前说过，张先生的订单1003已发货。\n手机号13812345678 验证码765432"
    assert await demo.say(query, [chunk(content=c) for c in draft]) == NOT_QUERIED
    await demo.decision()
    answer = order_answer(OrderStatus.PACKING)
    assert await demo.say("1003。", [chunk(tool())]) == answer
    await demo.decision()
    assert await demo.say(query, [answer]) == NOT_QUERIED
    await demo.decision()
    demo.lookup.assert_awaited_once_with("1003")
    assert all(m["role"] != "tool" for m in demo.requests[-2])
    assert [m["role"] for m in demo.requests[-1][-5:]] == ["user", "assistant", "tool", "assistant", "user"]
    rows = [json.loads(m.removeprefix("[OrderDecision] ")) for m in caplog.messages
            if m.startswith("[OrderDecision] ")]
    assert len(rows) == 7
    first, second, third = rows[-3:]
    assert all(row["call_id"] == "job-test" and row["phase"] == "select" for row in rows)
    assert [r["turn"] for r in rows[-3:]] == [5, 6, 7]
    assert first["offered"] == [LOOKUP] and first["tools"] == []
    assert first["evidence"] == "explicit" and first["response"] == "text"
    assert first["action"] == "fallback" and first["reason"] == "no_tool_selected"
    assert first["fallback"] == "not_queried" and first["text_chars"] == len(draft)
    assert first["draft_signals"] == ["history_reference", "status_words"]
    assert second["evidence"] == "followup" and second["tools"] == [LOOKUP]
    assert second["action"] == "submitted" and second["response"] == "tools"
    assert any("[Tool] turn=6 outcome=completed" in m and "call_id=job-test" in m for m in caplog.messages)
    assert third["repeated"] and third["reason"] == "no_tool_selected"
    assert "history_match" in third["draft_signals"]
    for secret in ("1003", "张先生", "13812345678", "765432", "secret-call-id", "私有系统话术", "发货", "打包"):
        assert secret not in "\n".join(caplog.messages)


async def test_same_order_requeries_with_new_status_and_preserves_spoken_history(demo):
    query = "请查一下演示订单1003。"
    demo.lookup.side_effect = [OrderStatus.PACKING, OrderStatus.SHIPPED]
    for status in (OrderStatus.PACKING, OrderStatus.SHIPPED):
        assert await demo.say(query, [chunk(tool(), tool())]) == order_answer(status)
    # 旧结果不能授权无单号请求，也不能在后端替代本轮结果。
    assert await demo.say("请查演示订单", [chunk(tool())]) == CLARIFY
    assert demo.lookup.await_count == 2
    first, second, third = demo.requests
    assert first[0] == second[0] == third[0]
    assert first[1:] == [{"role": "user", "content": query}]
    assert second[1:] == third[1:5] + first[1:]
    ids = set()
    for start, status in ((1, OrderStatus.PACKING), (5, OrderStatus.SHIPPED)):
        user, request, result, spoken = third[start:start + 4]
        assert user == first[1]
        call, = request["tool_calls"]
        ids.add(call["id"])
        assert call["function"]["name"] == LOOKUP
        assert json.loads(call["function"]["arguments"]) == {"order_id": "1003"}
        assert result["role"] == "tool" and result["tool_call_id"] == call["id"]
        assert json.loads(result["content"]) == {
            "historical": True, "outcome": "completed", "status": status.name.lower(),
        }
        assert spoken == {"role": "assistant", "content": order_answer(status)}
    assert len(ids) == 2
    assert all(isinstance(i, llm.ChatMessage) for i in demo.ctx.items)


async def test_exec_history_is_bounded_and_paired_with_visible_user_ids(demo):
    for i in range(9):
        await demo.say(f"查演示订单100{i}", [chunk(tool(arguments=json.dumps({"order_id": f"100{i}"})))])
    await demo.say("你好", ["您好"])
    messages = demo.requests[-1]
    assert len([m for m in messages if m["role"] == "tool"]) == 8
    assert messages[2]["content"] == order_answer(OrderStatus.PACKING)
    assert messages[3]["content"] == "查演示订单1001"
    assert messages[4]["tool_calls"]
    demo.ctx.items[:] = [demo.ctx.items[0], *demo.ctx.items[-3:]]
    await demo.say("查演示订单1008", [chunk(tool())])
    assert all(m["role"] != "tool" and "tool_calls" not in m for m in demo.requests[-1])
    assert demo.lookup.await_count == 9


@pytest.mark.parametrize("interrupted, intervening, question", [
    (False, None, "刚才说到哪里了？"),
    (True, ("换个话题。", "好的。"), "刚才说到哪里了？"),
    (True, ("停一下。", "您还想问什么？"), "刚才说到哪里了？"),
    (True, None, "刚才查到什么状态？"),
    (True, None, "刚才说到哪里了？再帮我查一下演示订单1003。"),
])
async def test_playback_recall_does_not_override_other_turns(demo, interrupted, intervening, question):
    await demo.say("查演示订单1003", [chunk(tool())])
    demo.ctx.items[-1].interrupted = interrupted
    if intervening:
        await demo.say(intervening[0], [intervening[1]])
    count = len(demo.requests)
    await demo.say(question, [chunk(tool())] if "1003" in question else ["您好。"])
    assert len(demo.requests) == count + 1
    assert demo.lookup.await_count == (2 if "1003" in question else 1)


async def test_failed_and_missing_orders_survive_resume_but_mixed_calls_do_not(demo):
    demo.lookup.side_effect = [RuntimeError("private data"), OrderStatus.NOT_FOUND]
    for _ in range(2):
        await demo.say("查演示订单1003", [chunk(tool())])
    await demo.say("查演示订单1003", [chunk(tool(), tool("other"))], ["请确认。"])
    await demo.say("谢谢", ["好的。"])
    select, resume, after = demo.requests[-3:]
    for request in (select, resume, after):
        results = [m for m in request if m["role"] == "tool"]
        assert json.loads(results[0]["content"]) == {"historical": True, "outcome": "failed"}
        assert json.loads(results[1]["content"]) == {
            "historical": True, "outcome": "completed", "status": "not_found",
        }
        assert len(results) == (4 if request is resume else 2)
        assert "private data" not in str(request)
    assert demo.lookup.await_count == 2


@pytest.mark.parametrize("text, response, reason, answer", [
    ("查演示订单1003", [], "empty_response", NOT_QUERIED),
    ("查演示订单100", ["请您重报"], "unconfirmed_order", CLARIFY),
    ("查演示订单100", [chunk(tool())], "unconfirmed_order", CLARIFY),
    ("查演示订单1001", [chunk(tool())], "order_mismatch", CLARIFY),
    ("查演示订单1003", [chunk(tool(arguments="sensitive-token"))], "invalid_arguments", CLARIFY),
    ("查演示订单1003", [chunk(tool(arguments='{"order_id":"xyz"}'))], "invalid_arguments", CLARIFY),
])
async def test_fallback_reason(demo, text, response, reason, answer):
    assert await demo.say(text, response) == answer
    event = await demo.decision()
    assert event.action == "fallback" and event.reason == reason
    assert event.fallback == ("clarify" if answer == CLARIFY else "not_queried")
    assert "sensitive-token" not in repr(asdict(event))
    demo.lookup.assert_not_awaited()


async def test_echo_and_late_tool_are_distinct_from_submission(demo):
    text = "请查一下演示订单1003。"
    assert await demo.say(text, [text]) == NOT_QUERIED
    assert (await demo.decision()).draft_signals == ("input_echo",)
    assert await demo.say("你好", ["您好。", chunk(tool())]) == "您好。"
    event = await demo.decision()
    assert event.action == "reply" and event.response == "tools_and_text"
    assert event.calls == event.ignored == 1
    demo.lookup.assert_not_awaited()


async def test_mixed_and_ignored_tool_names_are_safe(demo, caplog):
    private = "private-name\n[Tool]"
    calls = chunk(tool(), tool(private), content="私有正文")
    assert await demo.say("查演示订单1003", [calls], [chunk(tool()), "我无权查询" + "密" * 300]) == NOT_QUERIED
    select, resume = await demo.decision(), await demo.decision()
    assert select.phase == "select" and select.action == "analysis"
    assert select.response == "tools_and_text" and select.calls == 2
    assert select.tools == (LOOKUP, "unknown") and select.reason == "mixed_tools"
    assert resume.phase == "resume" and resume.action == "fallback" and resume.reason == "mixed_tools"
    assert resume.offered == () and resume.ignored == 1
    assert resume.draft_signals == ("refusal_words", "truncated")
    assert not any(s in caplog.text for s in ("private-name", "私有正文", "我无权查询", "密密"))
    demo.lookup.assert_not_awaited()


@pytest.mark.parametrize("error, action", [(asyncio.CancelledError, "cancelled"), (RuntimeError, "error")])
async def test_aborted_model_stream_does_not_report_a_fallback(demo, caplog, error, action):
    with pytest.raises(error):
        await demo.say("查演示订单1003", ["内部草稿", error("private-error")])
    event = await demo.decision()
    assert event.action == action and event.fallback == "none"
    assert "private-error" not in caplog.text and "内部草稿" not in caplog.text
    demo.lookup.assert_not_awaited()


async def test_demo_off_has_no_decision_logging(caplog):
    caplog.set_level(logging.INFO)
    call = Demo(enabled=False)
    try:
        assert await call.say("查演示订单1003", ["您好"]) == "您好"
        await asyncio.sleep(0)
        assert call.observed.empty()
        assert "[OrderDecision]" not in caplog.text
    finally:
        await call.scheduler.close()
