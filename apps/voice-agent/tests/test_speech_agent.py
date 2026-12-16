"""使用 LiveKit 会话验证流式语音合成和插话打断。"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator
import time

from livekit import agents, rtc
from livekit.agents import llm, tts, vad
from livekit.agents.voice import io
import pytest

from voice_agent import order_lookup, pipeline_factory
from voice_agent.scheduling import AgentScheduler, Trigger
from voice_agent.speech_agent import SpeechAgent, _speech_segments


@pytest.mark.parametrize(
    ("chunks", "segments"),
    [
        (["请", "稍等，正在", "查询。还有", "一项"], ["请稍等，", "正在查询。", "还有一项"]),
        (["Hi, how", " are you?", " Good!"], ["Hi,", " how are you?", " Good!"]),
        (["共1,", "200.50元，税率为0.", "05。"], ["共1,200.50元，", "税率为0.05。"]),
        (["共2.", " 请核对."], ["共2.", " 请核对."]),
        ([" ，。", " ", "无标点尾段", " "], [" 无标点尾段 "]),
        ([" ", "，，", ""], []),
    ],
)
async def test_segments_across_chunks(chunks: list[str], segments: list[str]) -> None:
    async def source() -> AsyncGenerator[str, None]:
        for chunk in chunks:
            yield chunk

    assert [segment async for segment in _speech_segments(source())] == segments


class _TestVADStream(vad.VADStream):
    async def _main_task(self) -> None:
        await asyncio.Future()

    def speech_detected(self, duration: float) -> None:
        self._event_ch.send_nowait(
            vad.VADEvent(
                type=vad.VADEventType.INFERENCE_DONE,
                speech_duration=duration,
                samples_index=round(16_000 * duration),
                timestamp=duration,
                silence_duration=0.0,
                probability=1.0,
                speaking=True,
            )
        )


class _TestVAD(vad.VAD):
    def __init__(self) -> None:
        super().__init__(capabilities=vad.VADCapabilities(update_interval=0.032))

    def stream(self) -> _TestVADStream:
        self.active_stream = _TestVADStream(self)
        return self.active_stream


class _TestTTS(tts.TTS):
    def __init__(
        self,
        *,
        streaming: bool = True,
        hold_synthesis: bool = False,
        frames_per_segment: int = 1,
        word_timings: dict[str, list[io.TimedString]] | None = None,
    ) -> None:
        super().__init__(
            capabilities=tts.TTSCapabilities(streaming=streaming), sample_rate=24_000, num_channels=1
        )
        self.segments: list[str] = []
        self.closed_at: float | None = None
        self.hold_synthesis = hold_synthesis
        self.frames_per_segment = frames_per_segment
        self.word_timings = word_timings or {}

    def synthesize(self, text, *, conn_options) -> tts.ChunkedStream:
        assert not self.capabilities.streaming
        self.segments.append(text)
        return _TestSynthesisChunk(tts=self, input_text=text, conn_options=conn_options)

    def stream(self, *, conn_options) -> tts.SynthesizeStream:
        assert self.capabilities.streaming
        return _TestSynthesis(tts=self, conn_options=conn_options)


class _TestSynthesisChunk(tts.ChunkedStream):
    async def _run(self, output: tts.AudioEmitter) -> None:
        output.initialize(
            request_id="test", sample_rate=24_000, num_channels=1, mime_type="audio/pcm"
        )
        output.push_frame(rtc.AudioFrame.create(24_000, 1, 480))


class _TestSynthesis(tts.SynthesizeStream):
    async def _run(self, output: tts.AudioEmitter) -> None:
        engine = self._tts
        assert isinstance(engine, _TestTTS)
        output.initialize(
            request_id="test", sample_rate=24_000, num_channels=1, mime_type="audio/pcm",
            stream=True, frame_size_ms=20,
        )
        pending = ""
        try:
            async for item in self._input_ch:
                if isinstance(item, str):
                    pending += item
                elif pending:
                    engine.segments.append(pending)
                    output.start_segment(segment_id=str(len(engine.segments)))
                    if timings := engine.word_timings.get(pending):
                        output.push_timed_transcript(timings)
                    for _ in range(engine.frames_per_segment):
                        output.push_frame(rtc.AudioFrame.create(24_000, 1, 480))
                    output.end_segment()
                    pending = ""
                    if engine.hold_synthesis:
                        await asyncio.Future()
        finally:
            engine.closed_at = time.perf_counter()


class _TestAudioOutput(io.AudioOutput):
    def __init__(self, *, sample_rate: int | None = None) -> None:
        super().__init__(
            label="test", capabilities=io.AudioOutputCapabilities(pause=True), sample_rate=sample_rate
        )
        self.received = asyncio.Event()
        self.flushed = asyncio.Event()
        self.buffered: list[rtc.AudioFrame] = []
        self.cleared_at: float | None = None
        self.playback_position = 0.0

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await super().capture_frame(frame)
        if self.sample_rate is not None:
            assert frame.sample_rate == self.sample_rate
        self.buffered.append(frame)
        self.on_playback_started(created_at=time.time())
        self.received.set()

    def flush(self) -> None:
        super().flush()
        if self.buffered:
            self.flushed.set()

    def clear_buffer(self) -> None:
        if self.buffered:
            self.cleared_at = time.perf_counter()
            self.finish(interrupted=True)

    def finish(self, *, interrupted: bool = False) -> None:
        position = (
            self.playback_position if interrupted else sum(frame.duration for frame in self.buffered)
        )
        self.buffered.clear()
        self.flushed.clear()
        self.on_playback_finished(playback_position=position, interrupted=interrupted)

    def pause(self) -> None:
        raise AssertionError("Expected cancellation instead of pausing speech")


@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "non-streaming"])
async def test_tts_node_synthesizes_all_segments_in_order(streaming: bool) -> None:
    engine = _TestTTS(streaming=streaming)
    session = agents.AgentSession(tts=engine)
    agent = SpeechAgent(instructions="test")

    async def source() -> AsyncGenerator[str, None]:
        yield "请**稍等**，正在"
        yield "查询。"
        yield "谢谢"

    try:
        await session.start(agent=agent)
        frames = [frame async for frame in agent.tts_node(source(), agents.ModelSettings())]
        assert engine.segments == ["请稍等，", "正在查询。", "谢谢"]
        assert sum(frame.duration for frame in frames) >= 0.060
    finally:
        await session.aclose()


@pytest.mark.parametrize(
    ("greeting", "playback_position", "word_timings", "interrupted", "expected"),
    [
        (False, 0.0, [], True, []),
        (False, 0.115, [], True, ["开头，"]),
        (False, 0.150, [("继续", 0.03), ("说明", 0.07)], True, ["开头，继续"]),
        (False, 0.150, [("另外", 0.03), ("继续", 0.04)], True, ["开头，"]),
        (True, 0.150, [("继续", 0.03), ("说明", 0.07)], True, ["开头，继续"]),
        (False, 0.0, [], False, ["开头，继续说明。未播尾段。"]),
    ],
    ids=["buffered-only", "segment-fallback", "aligned-word", "unaligned-word", "greeting", "complete"],
)
async def test_next_reply_sees_only_the_played_text(
    greeting: bool,
    playback_position: float,
    word_timings: list[tuple[str, float]],
    interrupted: bool,
    expected: list[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    text = "开头，继续说明。未播尾段。"
    engine = _TestTTS(
        frames_per_segment=5,
        word_timings={
            "继续说明。": [io.TimedString(text=word, end_time=end) for word, end in word_timings]
        },
    )
    # 验证 TTS 与 LiveKit 音频出口采样率不同的房间路径。
    output = _TestAudioOutput(sample_rate=48_000)
    output.playback_position = playback_position
    model = pipeline_factory.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})
    session = agents.AgentSession(tts=engine, llm=model)
    session.output.audio = output
    reply_contexts: list[llm.ChatContext] = []

    class TestAgent(SpeechAgent):
        async def llm_node(self, chat_ctx, tools, model_settings):
            reply_contexts.append(chat_ctx.copy())
            yield "收到。" if chat_ctx.items[-1].text_content == "请继续" else text

    def replies(chat_ctx: llm.ChatContext) -> list[str | None]:
        return [
            item.text_content
            for item in chat_ctx.items
            if isinstance(item, llm.ChatMessage) and item.role == "assistant"
        ]

    caplog.set_level("INFO", logger="voice_agent.playback")
    try:
        await session.start(agent=TestAgent(instructions="test"))
        first = session.say(text) if greeting else session.generate_reply(user_input="第一轮")
        await asyncio.wait_for(output.flushed.wait(), timeout=2)
        assert engine.segments == ["开头，", "继续说明。", "未播尾段。"]
        if interrupted:
            first.interrupt()
        else:
            output.finish()
        await asyncio.wait_for(first.wait_for_playout(), timeout=2)
        assert replies(session.history) == expected
        assert f"played_chars={sum(map(len, expected))} " in caplog.text
        if interrupted:
            assert f"played_ms={playback_position * 1000:.1f} " in caplog.text

        second = session.generate_reply(user_input="请继续")
        await asyncio.wait_for(output.flushed.wait(), timeout=2)
        assert replies(reply_contexts[-1]) == expected
        assert reply_contexts[-1].items[-1].text_content == "请继续"
        # 第二次打断的播放位置是独立的，不能把上一轮进度计入本轮。
        output.playback_position = 0.0
        second.interrupt()
        await asyncio.wait_for(second.wait_for_playout(), timeout=2)
        assert replies(session.history) == expected
    finally:
        await session.aclose()


async def test_one_second_child_falls_back_to_speech_at_500ms(
    monkeypatch: pytest.MonkeyPatch, record_property
) -> None:
    started = []
    finished = asyncio.Event()

    async def child(event, inputs):
        if event.text == "其他问题":
            return "另一条建议"
        started.append(time.perf_counter())
        await asyncio.sleep(1)
        finished.set()
        return "慢任务结果"

    def unexpected_model(*args):
        pytest.fail("超时回复不应等待模型")

    monkeypatch.setattr(agents.Agent.default, "llm_node", staticmethod(unexpected_model))
    scheduler = AgentScheduler(
        {"slow": child}, {Trigger.USER_TURN: (("slow",),)},
        cacheable=frozenset({"slow"}), timeout_ms=500, backup_prompt="暂时无法确认。",
    )
    output = _TestAudioOutput()
    engine = _TestTTS()
    model = pipeline_factory.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})
    session = agents.AgentSession(llm=model, tts=engine)
    session.output.audio = output
    try:
        await session.start(agent=SpeechAgent(instructions="test", scheduler=scheduler))
        await scheduler.connect()
        handle = session.generate_reply(user_input="问题")
        await asyncio.wait_for(output.received.wait(), timeout=2)
        elapsed = time.perf_counter() - started[0]
        record_property("fallback_frame_ms", round(elapsed * 1000, 1))
        assert 0.48 <= elapsed < 0.65  # 含事件循环调度和模拟 TTS 的开销
        assert not finished.is_set()
        assert engine.segments == ["暂时无法确认。"]
        await asyncio.wait_for(output.flushed.wait(), timeout=1)
        output.finish()
        await asyncio.wait_for(handle.wait_for_playout(), timeout=1)
        assert session.history.items[-1].text_content == "暂时无法确认。"
        assert await scheduler.user_turn("其他问题") == {"slow": "另一条建议"}
        await asyncio.wait_for(finished.wait(), timeout=1)
        assert await scheduler.user_turn("问题") == {"slow": "慢任务结果"}
        assert len(started) == 1
        assert "慢任务结果" not in str(session.history.items)
        assert engine.segments == ["暂时无法确认。"]
    finally:
        await session.aclose()


def test_demo_tool_registration_requires_explicit_opt_in() -> None:
    assert order_lookup.build_tools({}) == []
    assert order_lookup.build_tools({"VOICE_AGENT_DEMO_ORDER_LOOKUP": "false"}) == []
    assert order_lookup.build_tools({"VOICE_AGENT_DEMO_ORDER_LOOKUP": "true"}) == [
        order_lookup.lookup_order
    ]
    with pytest.raises(ValueError, match="VOICE_AGENT_DEMO_ORDER_LOOKUP"):
        order_lookup.build_tools({"VOICE_AGENT_DEMO_ORDER_LOOKUP": "maybe"})


@pytest.mark.parametrize("case", ["slow", "fast", "interrupted", "early_interrupt"])
async def test_order_tool_plays_progress_then_continues_the_same_turn(
    monkeypatch: pytest.MonkeyPatch, record_property, case: str
) -> None:
    calls = []
    results = []
    turns = []
    started = asyncio.Event()
    completed = asyncio.Event()
    cancelled = asyncio.Event()
    original_lookup = order_lookup._demo_lookup

    async def lookup(order_id):
        calls.append((order_id, time.perf_counter()))
        started.set()
        try:
            if case in {"interrupted", "early_interrupt"}:
                await asyncio.Future()
            if case == "fast":
                return "演示订单已发货。"
            return await original_lookup(order_id)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        finally:
            completed.set()

    async def listener(event, inputs):
        turns.append(event.turn)

    async def model(agent, chat_ctx, tools, model_settings):
        outputs = [item for item in chat_ctx.items if isinstance(item, llm.FunctionCallOutput)]
        if outputs:
            results.extend(outputs)
            yield "演示订单已发货。"
        else:
            yield llm.ChatChunk(
                id="order-call",
                delta=llm.ChoiceDelta(
                    role="assistant",
                    tool_calls=[llm.FunctionToolCall(
                        name="lookup_order", call_id="order-1", arguments='{"order_id":"1001"}'
                    )],
                ),
            )

    monkeypatch.setattr(order_lookup, "_demo_lookup", lookup)
    monkeypatch.setattr(agents.Agent.default, "llm_node", staticmethod(model))
    scheduler = AgentScheduler({"listen": listener}, {Trigger.USER_TURN: (("listen",),)})
    tools = order_lookup.build_tools({"VOICE_AGENT_DEMO_ORDER_LOOKUP": "true"})
    agent = SpeechAgent(instructions="查询演示订单", tools=tools, scheduler=scheduler)
    output = _TestAudioOutput()
    engine = _TestTTS()
    llm_engine = pipeline_factory.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})
    session = agents.AgentSession(llm=llm_engine, tts=engine)
    session.output.audio = output
    try:
        await session.start(agent=agent)
        handle = session.generate_reply(user_input="查一下订单1001")
        if case == "early_interrupt":
            await asyncio.wait_for(started.wait(), timeout=2)
            handle.interrupt()
            await asyncio.wait_for(cancelled.wait(), timeout=2)
            await asyncio.wait_for(handle.wait_for_playout(), timeout=2)
            assert results == []
            assert engine.segments == []
            return
        await asyncio.wait_for(output.flushed.wait(), timeout=3)
        if case != "fast":
            elapsed = time.perf_counter() - calls[0][1]
            record_property("progress_ms", round(elapsed * 1000, 1))
            assert 0.49 <= elapsed < 0.9
            assert "".join(engine.segments) == order_lookup.ORDER_PROMPT
            assert not completed.is_set()
            if case == "interrupted":
                session.current_speech.interrupt()
                await asyncio.wait_for(cancelled.wait(), timeout=2)
                await asyncio.wait_for(handle.wait_for_playout(), timeout=2)
                assert results == []
                assert "".join(engine.segments) == order_lookup.ORDER_PROMPT
                return
            # 模拟提示仍在播放时结果已到达，不能抢播或重复播报。
            await asyncio.wait_for(completed.wait(), timeout=2)
            assert results == []
            output.finish()
            await asyncio.wait_for(output.flushed.wait(), timeout=2)
        assert len(calls) == 1 and calls[0][0] == "1001"
        prefix = order_lookup.ORDER_PROMPT if case == "slow" else ""
        assert "".join(engine.segments) == prefix + "演示订单已发货。"
        output.finish()
        await asyncio.wait_for(handle.wait_for_playout(), timeout=2)
        assert handle.exception() is None
        assert turns == [1]
        assert len(results) == 1 and "已发货" in results[0].output
        assert session.history.items[-1].text_content == "演示订单已发货。"
        assert order_lookup.ORDER_PROMPT not in str(session.history.items)
    finally:
        await session.aclose()


@pytest.mark.parametrize("greeting", [False, True], ids=["llm-reply", "greeting"])
async def test_vad_interrupts_current_speech_within_budget(
    monkeypatch: pytest.MonkeyPatch, greeting: bool, record_property
) -> None:
    detector = _TestVAD()
    engine = _TestTTS(hold_synthesis=True)
    output = _TestAudioOutput()
    llm_closed_at = None

    class TestAgent(SpeechAgent):
        async def llm_node(self, chat_ctx, tools, model_settings):
            nonlocal llm_closed_at
            try:
                yield "首段，尚未完成的尾段"
                await asyncio.Future()
            finally:
                llm_closed_at = time.perf_counter()

    # 使用正式的会话工厂和 TTS 节点，模型流由离线替身提供。
    monkeypatch.setattr(pipeline_factory, "build_stt", lambda *args: None)
    monkeypatch.setattr(pipeline_factory, "build_tts", lambda *args, **kwargs: engine)
    session = pipeline_factory.create_agent_session(
        vad_instance=detector, env={"DASHSCOPE_API_KEY": "test"}
    )
    session.output.audio = output
    try:
        await session.start(agent=TestAgent(instructions="test"))
        handle = session.say("首段，", allow_interruptions=True) if greeting else session.generate_reply()
        await asyncio.wait_for(output.received.wait(), timeout=2)
        assert engine.segments == ["首段，"]
        if not greeting:
            assert llm_closed_at is None

        detector.active_stream.speech_detected(0.192)
        await asyncio.sleep(0.032)
        assert not handle.interrupted
        assert output.buffered

        detected_at = time.perf_counter()
        detector.active_stream.speech_detected(0.224)
        await asyncio.wait_for(handle.wait_for_playout(), timeout=2)

        assert handle.interrupted
        assert output.buffered == []
        assert engine.segments == ["首段，"]
        assert output.cleared_at is not None
        assert engine.closed_at is not None
        assert 0 <= output.cleared_at - detected_at <= 0.050
        assert 0 <= engine.closed_at - detected_at <= 0.050
        record_property("clear_audio_ms", (output.cleared_at - detected_at) * 1000)
        record_property("cancel_tts_ms", (engine.closed_at - detected_at) * 1000)
        if not greeting:
            assert llm_closed_at is not None
            assert 0 <= llm_closed_at - detected_at <= 0.050
            record_property("cancel_llm_ms", (llm_closed_at - detected_at) * 1000)
    finally:
        await session.aclose()
