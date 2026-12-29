import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from voice_agent.application.scheduling.context import main_state, model_input
from voice_agent.bootstrap.providers import analysis_endpoints
from voice_agent.bootstrap.scheduling import ModelConfig, load_schedule
from voice_agent.domain.conversation.memory import (
    CallMemory, Change, CommunicationState, Intent, Message, Needs,
)
from voice_agent.infrastructure.analysis import ModelAnalyzer, parse_analysis


def snapshot():
    memory = CallMemory()
    history = (
        Message("a", "user", "预算100元"), Message("b", "assistant", "还有吗"),
        Message("c", "user", "要千兆"), Message("d", "assistant", "确认办理吗"),
    )
    first = memory.snapshot(1, history[0])
    memory.commit(first, Needs((Change("预算", "100元"),)))
    memory.commit(first, CommunicationState(("简短",)))
    return memory.snapshot(3, Message("m3", "user", "先这样吧"), history)


def test_minimal_role_specific_history_and_dependency_inputs():
    view = snapshot()
    intent = model_input("intent", view, {})
    assert intent == {
        "utterance": "先这样吧", "history": [
            {"role": "user", "text": "要千兆"}, {"role": "assistant", "text": "确认办理吗"},
        ],
    }
    needs = model_input("needs", view, {})
    assert needs["known_needs"] == {"预算": "100元"}
    assert needs["history"] == [{"role": "assistant", "text": "确认办理吗"}]
    assert "previous_signals" not in needs
    state = model_input("communication_state", view, {"intent": Intent((), True)})
    assert state["previous_signals"] == ["简短"]
    assert len(state["history"]) == 4 and "known_needs" not in state
    assert state["dependencies"] == {"intent": {"intents": [], "needs_clarification": True}}
    assert "m3" not in json.dumps([state, needs, intent])


def test_pending_text_appears_once_and_only_released_sources_can_be_recovered():
    memory = CallMemory()
    previous = Message("u1", "user", "150元")
    old = memory.snapshot(1, previous)
    memory.claim(old)
    history = (Message("q", "assistant", "预算多少"), previous)
    current = Message("u2", "user", "就这样")
    later = memory.snapshot(2, current, history)
    assert main_state(later, {"u1"}) == {}
    assert main_state(later, {}) == {"earlier_utterances": ["150元"]}
    data = model_input("needs", later, {})
    assert [row["text"] for row in data["history"]] == ["预算多少", "150元"]
    assert "source_ref" not in data
    memory.settle(old, committed=False)
    view = memory.snapshot(2, current, history)
    data = model_input("needs", view, {})
    assert data["history"][1]["source_ref"] == "h1"
    assert data["source_ref"] == "current"
    content = '{"changes":[{"field":"预算","op":"set","value":"150元","source_ref":"h1"}]}'
    assert parse_analysis("needs", content, view) == Needs((Change("预算", "150元", "h1"),))
    for wrong in (content.replace("h1", "h2"), content.replace(',"source_ref":"h1"', "")):
        with pytest.raises(ValueError):
            parse_analysis("needs", wrong, view)


@pytest.mark.parametrize(("name", "raw", "expected"), [
    ("intent", '{"intents":[],"needs_clarification":true}', Intent((), True)),
    ("communication_state", '{"signals":null}', CommunicationState(None)),
    ("communication_state", '{"signals":[]}', CommunicationState(())),
    ("needs", '{"changes":[]}', Needs(())),
    ("needs", '{"changes":[{"field":"预算","op":"remove"}]}', Needs((Change("预算", None),))),
])
def test_valid_results(name, raw, expected):
    assert parse_analysis(name, raw, snapshot()) == expected


@pytest.mark.parametrize(("name", "raw"), [
    ("intent", '{"intents":[""],"needs_clarification":false}'),
    ("intent", '{"intents":[],"needs_clarification":0}'),
    ("communication_state", '{"signals":1}'),
    ("communication_state", '{"signals":["简短"],"signals":[]}'),
    ("communication_state", '{"signals":[],"custom":1}'),
    ("needs", '{"changes":['),
    ("needs", '{"changes":[{"field":"预算","op":"remove","value":null}]}'),
    ("needs", '{"changes":[{"field":"预算","op":"set"}]}'),
    ("needs", '{"changes":[{"field":" ","op":"remove"}]}'),
    ("needs", '{"changes":[{"field":"预算","op":"remove"},{"field":"预算","op":"set","value":"1"}]}'),
    ("needs", '{"changes":[{"field":"预算","op":"remove","source_ref":"current"}]}'),
])
def test_ambiguous_or_invalid_result_is_rejected_as_a_whole(name, raw):
    with pytest.raises(ValueError):
        parse_analysis(name, raw, snapshot())


def test_endpoint_override_does_not_modify_main_model_or_other_roles():
    env = {"DASHSCOPE_API_KEY": "token-1", "OPENAI_API_KEY": "token-2",
           "OPENAI_BASE_URL": "https://example.invalid/v1/", "VOICE_AGENT_LLM_MODEL": "main"}
    config = load_schedule("scheduling.example.yaml")
    models = {**config.models, "needs": ModelConfig("openai", "other", 0.2, 300)}
    endpoints = analysis_endpoints(models, env)
    assert endpoints["needs"].model == "other"
    assert endpoints["needs"].base_url == env["OPENAI_BASE_URL"]
    assert endpoints["intent"].model == endpoints["communication_state"].model == "qwen-flash"
    assert env["VOICE_AGENT_LLM_MODEL"] == "main"
    assert "token-" not in repr(endpoints)
    with pytest.raises(ValueError, match="agents.intent.model"):
        analysis_endpoints(models, {})


async def test_http_adapter_sends_no_tools_and_rejects_truncation_even_with_parseable_json():
    endpoints = analysis_endpoints(
        load_schedule("scheduling.example.yaml").models, {"DASHSCOPE_API_KEY": "test"},
    )
    http = MagicMock()
    response = http.post.return_value.__aenter__.return_value
    response.raise_for_status = MagicMock()
    choice = {"finish_reason": "stop", "message": {"content": '{"changes":[]}'}}
    response.json = AsyncMock(return_value={
        "choices": [choice], "usage": {"prompt_tokens": 33, "completion_tokens": 7},
    })
    analyze = ModelAnalyzer(http, endpoints)
    result = await analyze("needs", snapshot(), {})
    assert result.analysis == Needs(()) and (result.input_tokens, result.output_tokens) == (33, 7)
    request = http.post.call_args.kwargs
    assert request["allow_redirects"] is False
    body = request["json"]
    assert body["max_tokens"] == 256 and body["temperature"] == 0.1
    assert not body["stream"] and "tools" not in body
    assert json.loads(body["messages"][1]["content"])["known_needs"] == {"预算": "100元"}
    assert "source_ref" not in body["messages"][0]["content"]
    choice["finish_reason"] = "length"
    with pytest.raises(ValueError, match="incomplete"):
        await analyze("needs", snapshot(), {})


async def test_analysis_omits_empty_context_and_preserves_exact_utterance():
    http = MagicMock()
    response = http.post.return_value.__aenter__.return_value
    response.raise_for_status = MagicMock()
    response.json = AsyncMock(return_value={"choices": [
        {"finish_reason": "stop", "message": {"content": '{"signals":null}'}}
    ]})
    analyze = ModelAnalyzer(http, analysis_endpoints(
        load_schedule("scheduling.example.yaml").models, {"DASHSCOPE_API_KEY": "test"},
    ))
    current = Message("one", "user", "慢 一点")
    await analyze("communication_state", CallMemory().snapshot(1, current), {})
    body = http.post.call_args.kwargs["json"]
    assert body["messages"][1]["content"] == '{"utterance":"慢 一点"}'
    assert body["max_tokens"] == 80
    assert "明确时限和不能遗漏的内容须同时保留" in body["messages"][0]["content"]
    assert "先从 utterance 提取本轮新要求" in body["messages"][0]["content"]
    assert "不要把业务动作当成沟通偏好" in body["messages"][0]["content"]


async def test_intent_prompt_rejects_guessing_objects_and_sequencing_opposites():
    http = MagicMock()
    response = http.post.return_value.__aenter__.return_value
    response.raise_for_status = MagicMock()
    response.json = AsyncMock(return_value={"choices": [
        {"finish_reason": "stop", "message": {"content": '{"intents":[],"needs_clarification":true}'}}
    ]})
    analyze = ModelAnalyzer(http, analysis_endpoints(
        load_schedule("scheduling.example.yaml").models, {"DASHSCOPE_API_KEY": "test"},
    ))
    await analyze("intent", snapshot(), {})
    system = http.post.call_args.kwargs["json"]["messages"][0]["content"]
    assert "不能根据话题补出对象" in system and "不能把相反要求解释为先后执行" in system


async def test_recovery_requires_sources_but_does_not_leak_them_into_next_normal_request():
    http = MagicMock()
    response = http.post.return_value.__aenter__.return_value
    response.raise_for_status = MagicMock()
    choice = {"finish_reason": "stop", "message": {"content": '{"changes":[]}'}}
    response.json = AsyncMock(return_value={"choices": [choice]})
    analyze = ModelAnalyzer(http, analysis_endpoints(
        load_schedule("scheduling.example.yaml").models, {"DASHSCOPE_API_KEY": "test"},
    ))
    memory = CallMemory()
    old = memory.snapshot(1, Message("one", "user", "月预算100元"))
    memory.claim(old)
    memory.settle(old, committed=False)
    recovery = memory.snapshot(2, Message("two", "user", "改成150元"))
    memory.claim(recovery)
    choice["message"]["content"] = (
        '{"changes":[{"field":"预算","op":"set","value":"150元/月","source_ref":"current"}]}'
    )
    result = await analyze("needs", recovery, {})
    messages = http.post.call_args.kwargs["json"]["messages"]
    assert "source_ref" in messages[0]["content"]
    assert json.loads(messages[1]["content"])["history"][0]["source_ref"] == "h1"
    memory.commit(recovery, result.analysis)
    after = memory.snapshot(3, Message("three", "user", "预算不限"))
    choice["message"]["content"] = '{"changes":[{"field":"预算","op":"remove"}]}'
    result = await analyze("needs", after, {})
    messages = http.post.call_args.kwargs["json"]["messages"]
    assert all("source_ref" not in m["content"] for m in messages)
    assert after.needs == {"预算": "150元/月"}
    assert result.analysis == Needs((Change("预算", None),))


@pytest.mark.parametrize("content", [
    '{"changes":[{"field":"monthly_budget","op":"set","value":100,"source_ref":"current"}]}',
    '{"changes":[{"field":"预算","op":"set","value":150}]}',
])
def test_numeric_model_values_are_not_silently_committed_without_units(content):
    with pytest.raises(ValueError):
        parse_analysis("needs", content, snapshot())
