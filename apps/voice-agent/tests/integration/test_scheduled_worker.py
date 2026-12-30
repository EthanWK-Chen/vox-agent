"""Worker 在本地加载固定计划，关闭和启动异常不会遗留等待与 HTTP 客户端。"""

import asyncio
import json
import logging
from pathlib import Path
import pickle
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
import yaml
from livekit.agents import llm
from livekit.plugins import aliyun

from voice_agent.bootstrap import pipeline, providers, worker
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.domain.conversation.order import OrderStatus


async def test_real_demo_timeout_while_prompt_has_no_consumer():
    orders = worker.OrderQueries(worker.demo_order_lookup)
    try:
        async with asyncio.timeout(6):
            item = orders.submit(1, ["1004"])
            assert await item.result == {"1004": OrderStatus.UNAVAILABLE}
            assert item.prompt.result() == worker.PROMPTS[0]
    finally:
        await orders.close()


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
    monkeypatch.delenv("VOICE_AGENT_DEMO_ORDER_LOOKUP", raising=False)
    local = tmp_path / "config.yaml"
    example = Path(__file__).resolve().parents[2] / "scheduling.example.yaml"
    data = yaml.safe_load(example.read_text(encoding="utf-8"))
    data["timeout"].update(wait_timeout_ms=325, execution_timeout_ms=4100)
    data["concurrency"]["max_concurrent_tasks"] = 5
    data["cache"]["max_entries"] = 12
    data["fallback"]["backup_prompt"] = "预热测试提示"
    data["agents"]["needs"]["execution_timeout_ms"] = 15000
    local.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    expected = load_schedule(str(local)).plan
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
    assert plan == expected
    assert plan.policy.wait_timeout_ms == 325
    assert plan.policy.backup_prompt == "预热测试提示"
    assert plan.execution_timeout_ms("needs") == 15000
    assert plan.rules["intent"].cache.key_fields == ("utterance", "last_assistant_message")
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


@pytest.mark.parametrize("with_analysis", [True, False])
def test_demo_order_opt_in_reaches_prewarm_with_or_without_analysis(monkeypatch, with_analysis, caplog):
    caplog.set_level(logging.INFO, logger=worker.__name__)
    monkeypatch.delenv("VOICE_AGENT_SCHEDULE_PATH", raising=False)
    monkeypatch.delenv("VOICE_AGENT_DEMO_ORDER_LOOKUP", raising=False)
    monkeypatch.setattr(worker, "load_vad", lambda: None)
    assert worker.build_worker_options().prewarm_fnc is worker.prewarm
    if with_analysis:
        monkeypatch.setenv("VOICE_AGENT_SCHEDULE_PATH", "scheduling.example.yaml")
        monkeypatch.setenv("DASHSCOPE_API_KEY", "test")
    monkeypatch.setenv("VOICE_AGENT_DEMO_ORDER_LOOKUP", "true")
    monkeypatch.setenv("VOICE_AGENT_DEMO_ORDER_PROMPTS", " 稍等。|稍等。|正在核对。")
    setup = pickle.loads(pickle.dumps(worker.build_worker_options().prewarm_fnc))
    assert "[OrderDemo] enabled=true" in caplog.text
    assert "正在核对" not in caplog.text
    caplog.clear()
    monkeypatch.setenv("VOICE_AGENT_DEMO_ORDER_LOOKUP", "false")
    proc = SimpleNamespace(userdata={})
    setup(proc)
    assert proc.userdata["order_prompts"] == ("稍等。", "正在核对。")
    assert bool(proc.userdata["schedule"][0].tools) == with_analysis
    other = SimpleNamespace(userdata={})
    worker.build_worker_options().prewarm_fnc(other)
    assert "[OrderDemo] enabled=false" in caplog.text
    assert "order_prompts" not in other.userdata


@pytest.mark.parametrize("flag, phrases", [
    ("sometimes", ""), ("true", " |稍等"), ("true", "。"), ("true", "字" * 33)
])
def test_invalid_demo_settings_fail_before_accepting_a_call(monkeypatch, flag, phrases):
    monkeypatch.delenv("VOICE_AGENT_SCHEDULE_PATH", raising=False)
    monkeypatch.setenv("VOICE_AGENT_DEMO_ORDER_LOOKUP", flag)
    monkeypatch.setenv("VOICE_AGENT_DEMO_ORDER_PROMPTS", phrases)
    with pytest.raises(ValueError, match="VOICE_AGENT_DEMO_ORDER"):
        worker.build_worker_options()


@pytest.mark.parametrize("scheduling", [True, False])
async def test_preemptive_generation_switch_only_applies_when_enabled(monkeypatch, scheduling):
    for name in ("load_vad", "build_stt", "build_llm", "build_tts"):
        monkeypatch.setattr(providers, name, lambda *a, **kw: None)
    session = pipeline.create_agent_session(env={}, scheduling=scheduling)
    assert session.options.preemptive_generation["enabled"] is (not scheduling)
    assert session.turn_detection.model == "turn-detector-v1-mini"
    await session.aclose()


@pytest.mark.parametrize("scenario", [
    "ready", "waiting", "failed", "console", "early_close", "summary_error", "blocked_io", "demo",
])
async def test_worker_lifecycle_shares_one_cleanup(monkeypatch, scenario, caplog):
    caplog.set_level(logging.INFO)
    if scenario == "summary_error":
        broken = MagicMock(side_effect=RuntimeError("私有异常正文"))
        monkeypatch.setattr(worker, "log_schedule_summary", broken)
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
    if scenario == "demo":
        ctx.proc.userdata = {"schedule": (worker.Plan({}), {}), "order_prompts": ("请稍等。",)}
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
    blocked = asyncio.Event()
    disconnected = asyncio.Event()
    exited = asyncio.Event()
    if scenario == "blocked_io":
        async def analyze(*_):
            blocked.set()
            while not disconnected.is_set():
                try:
                    await disconnected.wait()
                except asyncio.CancelledError:
                    continue
            exited.set()
            raise ConnectionError("已断开")

        http.close.side_effect = disconnected.set
        monkeypatch.setattr(worker, "ModelAnalyzer", lambda *_: analyze)
    monkeypatch.setattr(worker.aiohttp, "ClientSession", lambda: http)
    create = MagicMock(return_value=session)
    monkeypatch.setattr(worker, "create_agent_session", create)
    events = []

    schedulers = []

    class RecordingScheduler(worker.CallScheduler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs, listeners={"capture": events.append})
            schedulers.append(self)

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
        try:
            if scenario == "demo":
                scheduler, = schedulers
                reply = scheduler.begin("first", "查演示订单1004")
                item = reply.lookup_order(["1004"])
                assert await item.prompt == "请稍等。"
                assert not item.result.done()
            if scenario == "blocked_io":
                scheduler, = schedulers
                scheduler.begin("first", "合成样本")
                await blocked.wait()
                scheduler.finish("first", interrupted=True)
                await asyncio.sleep(0)
            callbacks["close"](None)
            await asyncio.gather(shutdown(), shutdown())
            if scenario == "demo":
                assert item.result.cancelled() and reply.finished
                assert "1004" not in caplog.text
            if scenario == "blocked_io":
                await exited.wait()
                assert "cleanup_timeout" in caplog.text
                assert scheduler.cache_size == 0
        finally:
            disconnected.set()
    http.close.assert_awaited_once()
    session.off.assert_called_once_with("close", callbacks["close"])
    prefix = "[ScheduleSummary] "
    if scenario == "summary_error":
        broken.assert_called_once()
        assert "summary_error=RuntimeError" in caplog.text
        assert "私有异常正文" not in caplog.text
    else:
        line, = [line for line in caplog.messages if line.startswith(prefix)]
        summary = json.loads(line.removeprefix(prefix))
        assert summary["call_id"] == "job"
        assert summary["turns"] == int(scenario in {"blocked_io", "demo"})
        assert summary["executions"] == int(scenario == "blocked_io")
        if scenario == "blocked_io":
            assert summary["cancelled"] == 1 and summary["failed"] == 0
        assert summary["cache_hit_rate"] is None
        assert "测试" not in line and "您好" not in line
    if scenario in ("waiting", "failed", "early_close"):
        assert not events
        session.say.assert_not_called()
    else:
        middle = ["user_turn"] if scenario in {"blocked_io", "demo"} else []
        assert [event.kind.value for event in events] == ["connected", *middle, "hangup"]
        session.say.assert_called_once()
    if scenario == "console":
        ctx.wait_for_participant.assert_not_awaited()
