"""Worker 在本地加载固定计划，关闭和启动异常不会遗留等待与 HTTP 客户端。"""

import asyncio
from pathlib import Path
import pickle
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from livekit.agents import llm
from livekit.plugins import aliyun

from voice_agent.bootstrap import pipeline, providers, worker
from voice_agent.bootstrap.scheduling import load_schedule


@pytest.fixture
def empty_response():
    class EmptyResponse:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        def __aiter__(self):
            return self

        async def __anext__(self):
            raise StopAsyncIteration

    return EmptyResponse()


async def test_scheduled_dashscope_temperature_reaches_streaming_api_without_mutating_options(empty_response):
    env = {"DASHSCOPE_API_KEY": "test", "VOICE_AGENT_LLM_TEMPERATURE": "0.35"}
    baseline = providers.build_llm("dashscope", env)
    model = providers.build_llm("dashscope", env, scheduling=True)
    assert type(baseline) is aliyun.LLM
    create = AsyncMock(return_value=empty_response)
    model._client.chat.completions.create = create
    try:
        extra = {"max_tokens": 45}
        for options, expected in [(extra, 0.35), ({"temperature": 0.1}, 0.1)]:
            async with model.chat(chat_ctx=llm.ChatContext(), extra_kwargs=options) as chunks:
                assert [chunk async for chunk in chunks] == []
            assert create.call_args.kwargs["temperature"] == expected
        assert extra == {"max_tokens": 45}
        assert create.call_args_list[0].kwargs["max_tokens"] == 45
    finally:
        await baseline.aclose()
        await model.aclose()


async def test_dashscope_allows_a_batch_only_for_multiple_automatic_tools(empty_response):
    @llm.function_tool
    async def first() -> None:
        """First analysis."""

    @llm.function_tool
    async def second() -> None:
        """Second analysis."""

    model = providers.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"}, scheduling=True)
    create = AsyncMock(return_value=empty_response)
    model._client.chat.completions.create = create
    try:
        for tools, options, expected in [
            ([first, second], {"tool_choice": "auto"}, True),
            ([first, second], {"tool_choice": "auto", "parallel_tool_calls": False}, False),
            ([first, second], {"tool_choice": "required"}, None),
            ([first], {"tool_choice": "auto"}, None),
            ([], {}, None),
        ]:
            async with model.chat(chat_ctx=llm.ChatContext(), tools=tools, **options) as chunks:
                assert [chunk async for chunk in chunks] == []
            assert create.call_args.kwargs.get("parallel_tool_calls") is expected
    finally:
        await model.aclose()


def test_prewarm_transfers_fixed_plan_without_keys(monkeypatch, tmp_path):
    local = tmp_path / "config.yaml"
    example = Path(__file__).resolve().parents[2] / "scheduling.example.yaml"
    local.write_bytes(example.read_bytes())
    monkeypatch.setenv("VOICE_AGENT_SCHEDULE_PATH", str(local))
    monkeypatch.setenv("DASHSCOPE_API_KEY", "private-test-key")
    monkeypatch.setattr(worker, "load_vad", lambda: None)
    options = worker.build_worker_options()
    packed = pickle.dumps(options.prewarm_fnc)
    assert b"private-test-key" not in packed
    local.write_text("enabled: false", encoding="utf-8")
    proc = SimpleNamespace(userdata={})
    pickle.loads(packed)(proc)
    plan, endpoints = proc.userdata["schedule"]
    assert plan.tools == ("intent", "communication_state")
    assert endpoints["needs"].max_output_tokens == 256
    assert worker.build_worker_options().prewarm_fnc is worker.prewarm
    monkeypatch.delenv("VOICE_AGENT_SCHEDULE_PATH")
    assert worker.build_worker_options().prewarm_fnc is worker.prewarm


def test_startup_rejects_missing_keys_and_bad_config(monkeypatch, tmp_path):
    monkeypatch.delenv("DASHSCOPE_API_KEY", raising=False)
    monkeypatch.setenv("VOICE_AGENT_SCHEDULE_PATH", "scheduling.example.yaml")
    with pytest.raises(ValueError, match="agents.intent.model"):
        worker.build_worker_options()
    local = tmp_path / "config.yaml"
    local.write_text("enabled: true\nmodels: {}\nagents: {unregistered: {}}", encoding="utf-8")
    monkeypatch.setenv("VOICE_AGENT_SCHEDULE_PATH", str(local))
    with pytest.raises(ValueError, match="unregistered agent"):
        worker.build_worker_options()


@pytest.mark.parametrize("scheduling", [True, False])
async def test_preemptive_generation_switch_only_applies_when_enabled(monkeypatch, scheduling):
    for name in ("load_vad", "build_stt", "build_llm", "build_tts"):
        monkeypatch.setattr(providers, name, lambda *a, **kw: None)
    session = pipeline.create_agent_session(env={}, scheduling=scheduling)
    assert session.options.preemptive_generation["enabled"] is (not scheduling)
    assert session.turn_detection.model == "turn-detector-v1-mini"
    await session.aclose()


@pytest.mark.parametrize("scenario", ["ready", "waiting", "failed", "console", "early_close"])
async def test_worker_lifecycle_shares_one_cleanup(monkeypatch, scenario):
    waiting = asyncio.Event()

    async def participant():
        if scenario == "early_close":
            pytest.fail("closed session should not wait for participant")
        waiting.set()
        if scenario == "waiting":
            await asyncio.Future()
        return SimpleNamespace(identity="test")

    ctx = MagicMock()
    ctx.room = SimpleNamespace(name="room", metadata='{"systemPrompt":"测试","greeting":"您好"}')
    ctx.job = SimpleNamespace(id="job", room=ctx.room)
    ctx.connect = AsyncMock()
    ctx.is_fake_job.return_value = scenario == "console"
    ctx.wait_for_participant = AsyncMock(side_effect=participant)
    config = load_schedule("scheduling.example.yaml")
    ctx.proc = SimpleNamespace(userdata={"schedule": (config.plan, {})})
    session = MagicMock()
    callbacks = {}
    session.on.side_effect = lambda name, listener: callbacks.update({name: listener})
    async def start(**kwargs):
        if scenario == "failed":
            raise RuntimeError("start")
        if scenario == "early_close":
            callbacks["close"](None)

    session.start = AsyncMock(side_effect=start)
    http = MagicMock()
    http.close = AsyncMock()
    monkeypatch.setattr(worker.aiohttp, "ClientSession", lambda: http)
    create = MagicMock(return_value=session)
    monkeypatch.setattr(worker, "create_agent_session", create)
    events = []

    class RecordingScheduler(worker.CallScheduler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, listeners={"capture": events.append})

    monkeypatch.setattr(worker, "CallScheduler", RecordingScheduler)
    async with asyncio.timeout(2):
        startup = asyncio.create_task(worker.entrypoint(ctx))
        if scenario == "waiting":
            await waiting.wait()
            callbacks["close"](None)
        if scenario == "failed":
            with pytest.raises(RuntimeError, match="start"):
                await startup
        else:
            await startup
        assert create.call_args.kwargs["scheduling"]
        shutdown = ctx.add_shutdown_callback.call_args.args[0]
        callbacks["close"](None)
        await asyncio.gather(shutdown(), shutdown())
    http.close.assert_awaited_once()
    session.off.assert_called_once_with("close", callbacks["close"])
    if scenario in ("waiting", "failed", "early_close"):
        assert not events
        session.say.assert_not_called()
    else:
        assert [event.kind.value for event in events] == ["connected", "hangup"]
        session.say.assert_called_once()
    if scenario == "console":
        ctx.wait_for_participant.assert_not_awaited()
