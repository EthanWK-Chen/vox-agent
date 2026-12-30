"""使用 LiveKit 会话验证流式语音合成和插话打断。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
import time

from livekit import agents, rtc
from livekit.agents import llm, stt, tts, vad
from livekit.agents.voice import io
from livekit.plugins.aliyun.utils import to_chat_ctx
import pytest

from voice_agent.bootstrap import pipeline, providers
from voice_agent.application.ports.analysis import Result
from voice_agent.application.ports.orders import ORDER_AUDIO
from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.orders import OrderQueries
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.bootstrap.synthesis import synthesize, wrap_output
from voice_agent.domain.conversation.memory import Change, CommunicationState, Intent, Needs
from voice_agent.domain.conversation.order import PROMPTS, OrderStatus, order_answer
from voice_agent.domain.scheduling.plan import Plan
from voice_agent.domain.speech.playback import SynthesisSegment
from voice_agent.infrastructure.livekit.audio_output import PLAYBACK_SEGMENT, PlaybackAudioOutput
from voice_agent.interfaces.livekit.speech_agent import SpeechAgent


class _TestVADStream(vad.VADStream):
    async def _main_task(self) -> None:
        await asyncio.Future()

    def boundary(self, kind: vad.VADEventType) -> None:
        ended = kind == vad.VADEventType.END_OF_SPEECH
        self._event_ch.send_nowait(vad.VADEvent(
            type=kind, samples_index=16000, timestamp=1.0, speaking=not ended,
            speech_duration=1.0 if ended else 0.0, silence_duration=0.25 if ended else 0.0,
        ))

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


class _ScheduledTestAgent(SpeechAgent):
    """让 SDK 按真实 STT 端点顺序调用轮次回调。"""

    async def stt_node(self, audio, model_settings):
        while True:
            text = await self.transcripts.get()
            yield stt.SpeechEvent(type=stt.SpeechEventType.START_OF_SPEECH)
            yield stt.SpeechEvent(
                type=stt.SpeechEventType.FINAL_TRANSCRIPT,
                alternatives=[stt.SpeechData(language="zh", text=text)],
            )
            yield stt.SpeechEvent(type=stt.SpeechEventType.END_OF_SPEECH)


class _Transcript(io.TextOutput):
    def __init__(self):
        super().__init__(label="test", next_in_chain=None)
        self.text = ""

    async def capture_text(self, text):
        self.text += text

    def flush(self):
        pass


@pytest.mark.parametrize("phase", [
    "fast", "slow", "prompt_error", "before", "during", "gap", "answer", "early_result", "prep",
    "completed_prep", "recall_gap", "recall_during", "recall_answer", "recall_before", "recall_silent",
])
async def test_order_same_speech_and_interruption(monkeypatch, phase, caplog, record_property):
    recall = phase.startswith("recall_")
    silent_stop = phase == "recall_silent"
    phase = phase.removeprefix("recall_")
    if silent_stop:
        phase = "gap"
    caplog.set_level(logging.INFO, logger="voice_agent")
    detector, output = _TestVAD(), _TestAudioOutput()
    engine = _TestTTS(word_timings={
        "好的，": [io.TimedString(text="好", end_time=0.009)],
        "这笔演示订单已发货。": [io.TimedString(text="这笔", end_time=0.009)],
    })
    model = providers.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})
    started, release, stopped = asyncio.Event(), asyncio.Event(), asyncio.Event()
    handles, requests, submissions = [], [], []
    prompt = PROMPTS[1] if silent_stop or (recall and phase == "answer") else PROMPTS[0]
    answer = order_answer(OrderStatus.SHIPPED)

    async def lookup(key):
        submissions.append(time.perf_counter())
        started.set()
        try:
            if phase != "fast":
                await release.wait()
            return OrderStatus.SHIPPED
        finally:
            stopped.set()

    @asynccontextmanager
    async def chat(*, chat_ctx, tools, **kwargs):
        requests.append(chat_ctx.copy())

        async def stream():
            if len(requests) == 1:
                assert [t["function"]["name"] for t in llm.ToolContext(tools).parse_function_tools(
                    "openai"
                )] == ["lookup_order"]
                yield llm.ChatChunk(id="order", delta=llm.ChoiceDelta(
                    content="内部工具说明", tool_calls=[
                        llm.FunctionToolCall(call_id=str(i), name="lookup_order",
                                             arguments='{"order_id":"1001"}') for i in range(2)
                    ],
                ))
            else:
                yield llm.ChatChunk(id="next", delta=llm.ChoiceDelta(content="好的。"))
        yield stream()

    preparing = asyncio.Event()

    async def synthesis(session, text):
        if not preparing.is_set():
            preparing.set()
            if phase == "prompt_error":
                release.set()
                raise RuntimeError("private prompt error")
            if phase == "early_result":
                release.set()
                await stopped.wait()
            if phase in {"prep", "completed_prep"}:
                await asyncio.Future()
        async for frame in synthesize(session, text):
            yield frame

    monkeypatch.setattr(model, "chat", chat)
    orders = OrderQueries(lookup, prompts=(prompt,))
    scheduler = CallScheduler("test", Plan({}), None, orders=orders)
    session = agents.AgentSession(
        stt=providers.build_stt("dashscope", {"DASHSCOPE_API_KEY": "test"}),
        tts=engine, llm=model, vad=detector, aec_warmup_duration=None,
        tts_text_transforms=["filter_emoji"],
        turn_handling={
            "turn_detection": "stt", "preemptive_generation": {"enabled": False},
            "endpointing": {"min_delay": 0.0, "max_delay": 0.01},
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.2,
                             "min_words": 0, "resume_false_interruption": False},
        },
    )
    session.output.audio = output
    transcript = _Transcript()
    session.output.transcription = transcript
    session.on("speech_created", lambda event: handles.append(event.speech_handle))
    agent = _ScheduledTestAgent(instructions="演示", synthesize=synthesis,
                                wrap_output=wrap_output, scheduler=scheduler)
    agent.transcripts = asyncio.Queue()
    try:
        async with asyncio.timeout(5):
            await session.start(agent=agent)
            agent.transcripts.put_nowait("请查演示订单1001")
            await started.wait()
            expected = ""
            if phase in {"prep", "completed_prep"}:
                await preparing.wait()
                if phase == "completed_prep":
                    release.set()
                    while not orders.history_before(2):
                        await asyncio.sleep(0)
            if phase not in {"fast", "before", "prompt_error", "prep", "completed_prep"}:
                await output.flushed.wait()
                elapsed = time.perf_counter() - submissions[0]
                record_property("prompt_ms", elapsed * 1000)
                assert 0.499 <= elapsed < 1
                assert output.buffered[0].userdata[ORDER_AUDIO].phase == "prompt"
                assert session.history.messages()[-1].role != "assistant"
                if phase == "during":
                    output.playback_position = 0.01
                    expected = "好"
                else:
                    if phase == "slow":
                        release.set()
                        await stopped.wait()
                        await asyncio.sleep(0.02)
                        assert all(f.userdata.get(ORDER_AUDIO) is None for f in output.buffered[1:])
                    output.finish()
                    expected = prompt
            if phase not in {"before", "during", "gap", "prep", "completed_prep"}:
                if phase == "prompt_error":
                    await preparing.wait()
                release.set()
                await output.flushed.wait()
                assert output.buffered[0].userdata[ORDER_AUDIO].phase == "answer"
                if phase == "answer":
                    output.playback_position = 0.005 if recall else 0.01
                    if not recall:
                        expected += "这笔"
                else:
                    output.finish()
                    expected += answer
            if phase in {"before", "during", "gap", "answer", "prep", "completed_prep"}:
                detected = time.perf_counter()
                detector.active_stream.speech_detected(0.224)
                await handles[0].wait_for_playout()
                assert handles[0].interrupted
                if phase in {"during", "answer"}:
                    assert 0 <= output.cleared_at - detected <= 0.05
                    record_property("clear_ms", (output.cleared_at - detected) * 1000)
            await handles[0].wait_for_playout()
            await stopped.wait()
            assert len(submissions) == len(requests) == len(handles) == 1
            for history in (session.history, agent.chat_ctx):
                assert not any(isinstance(i, (llm.FunctionCall, llm.FunctionCallOutput)) for i in history.items)
                spoken = [m.text_content for m in history.messages() if m.role == "assistant"]
                assert spoken == ([expected] if expected else [])
            assert "private prompt error" not in caplog.text
            tool_logs = [m for m in caplog.messages if m.startswith("[Tool] turn=")]
            assert tool_logs and all("call_id=test" in m for m in tool_logs)
            if phase == "prompt_error":
                assert "prompt_failed=RuntimeError" in caplog.text
            if expected.endswith(answer):
                assert "first_frame=answer" in caplog.text
                assert transcript.text == expected
            if phase in {"before", "prep", "completed_prep"}:
                assert not transcript.text
            if recall:
                agent.transcripts.put_nowait("停一下。")
                await output.flushed.wait()
                if silent_stop:
                    handles[-1].interrupt()
                else:
                    output.finish()
                await handles[-1].wait_for_playout()
                assert handles[-1].interrupted == silent_stop
            agent.transcripts.put_nowait("刚才说到哪里了？" if recall else "换个话题")
            await output.flushed.wait()
            output.finish()
            await handles[-1].wait_for_playout()
            if recall:
                assert len(requests) == 2 and len(submissions) == 1
                wording = {
                    "before": "刚才那句，我没法确认说到了哪里。",
                    "during": "刚才我说到“好”这里。",
                    "gap": "刚才我说到“我来核对一下”这里。" if silent_stop else "刚才我说到“好的，我帮您查一下”这里。",
                    "answer": "刚才我说到“我来核对一下”这里。",
                }[phase]
                assert session.history.messages()[-1].text_content == wording
                assert "action=recall" in caplog.text
                return
            assert [m.text_content for m in requests[1].messages() if m.role == "assistant"] == (
                [expected] if expected else []
            )
            messages = to_chat_ctx(requests[1], None)
            index = next(i for i, m in enumerate(messages) if m.get("content") == "请查演示订单1001")
            call, result = messages[index + 1:index + 3]
            assert call["role"] == "assistant" and result["role"] == "tool"
            lookup_call, = call["tool_calls"]
            assert lookup_call["id"] == result["tool_call_id"]
            assert lookup_call["function"]["name"] == "lookup_order"
            assert json.loads(lookup_call["function"]["arguments"]) == {"order_id": "1001"}
            assert messages[index + 3]["content"] == (expected or "换个话题")
            data = json.loads(result["content"])
            if phase in {"during", "gap", "answer"}:
                assert data.pop("playback_interrupted") is True
            if phase in {"before", "during", "gap", "prep"}:
                assert data == {"historical": True, "outcome": "cancelled"}
            else:
                assert data == {
                    "historical": True, "outcome": "completed", "status": "shipped",
                }
    finally:
        await scheduler.close()
        await session.aclose()
    assert scheduler.summary["turns"] == 2
    assert scheduler.summary["main"]["requests"] == 2
    assert not orders.history_before(3)


async def test_early_final_and_late_tail_schedule_one_complete_turn(monkeypatch):
    detector = _TestVAD()
    committed = asyncio.Queue()
    changes = asyncio.Queue()
    finals = asyncio.Queue()
    requests = []

    async def analyze(name, snapshot, dependencies):
        requests.append((name, snapshot.turn, snapshot.current.text))
        return Result(Needs(()))

    class Capture(_ScheduledTestAgent):
        async def on_user_turn_completed(self, turn_ctx, new_message):
            await super().on_user_turn_completed(turn_ctx, new_message)
            committed.put_nowait(new_message.text_content)
            raise agents.StopResponse()

    monkeypatch.setattr(providers, "build_llm", lambda *a, **kw: None)
    monkeypatch.setattr(providers, "build_tts", lambda *a, **kw: _TestTTS())
    scheduler = CallScheduler("call", load_schedule("scheduling.example.yaml").plan, analyze)
    session = pipeline.create_agent_session(
        vad_instance=detector, env={"DASHSCOPE_API_KEY": "test"}, scheduling=True,
    )
    session.output.audio = _TestAudioOutput()
    session.on("user_state_changed", lambda ev: changes.put_nowait(ev.new_state))
    session.on("user_input_transcribed", lambda ev: finals.put_nowait(ev.transcript))
    agent = Capture(instructions="测试", synthesize=synthesize, wrap_output=wrap_output, scheduler=scheduler)
    agent.transcripts = asyncio.Queue()
    try:
        async with asyncio.timeout(6):
            await session.start(agent=agent)
            detector.active_stream.boundary(vad.VADEventType.START_OF_SPEECH)
            assert await changes.get() == "speaking"
            agent.transcripts.put_nowait("预算上限取消吧。")
            await finals.get()
            assert session.options.endpointing["min_delay"] == 0.65
            detector.active_stream.boundary(vad.VADEventType.END_OF_SPEECH)
            assert await changes.get() == "listening"
            # 模拟最后一段在 VAD 静音门槛之后 345 ms 到达。
            await asyncio.sleep(0.345)
            assert not requests and committed.empty()
            agent.transcripts.put_nowait("但是网速还是要千兆。")
            assert (await committed.get()).replace(" ", "") == "预算上限取消吧。但是网速还是要千兆。"
            detector.active_stream.boundary(vad.VADEventType.START_OF_SPEECH)
            assert await changes.get() == "speaking"
            assert session.options.endpointing["min_delay"] == 0.2
            detector.active_stream.boundary(vad.VADEventType.END_OF_SPEECH)
            assert await changes.get() == "listening"
            agent.transcripts.put_nowait("还有预算限制吗？")
            assert await committed.get() == "还有预算限制吗？"
            await asyncio.sleep(0)
            assert [(name, turn) for name, turn, _ in requests] == [("needs", 1), ("needs", 2)]
            assert requests[0][2].replace(" ", "") == "预算上限取消吧。但是网速还是要千兆。"
    finally:
        await session.aclose()
        await scheduler.close()


@pytest.mark.parametrize("mode", ["direct", "tools", "interrupt", "guarded"])
async def test_scheduled_voice_turn_preserves_playback_and_private_tool_history(monkeypatch, mode):
    calls, requests, handles, events = [], [], [], []
    background, tool_started = asyncio.Event(), asyncio.Event()
    cancelled = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        calls.append((name, snapshot.turn))
        if name == "needs":
            if mode == "direct" and snapshot.turn == 1:
                await background.wait()
            return Result(Needs((Change("预算", "150元"),)))
        if name == "intent":
            tool_started.set()
            if mode == "interrupt":
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return Result(Intent(("内部意图",), False))
        return Result(CommunicationState(("简短",)))

    scheduler = CallScheduler("call", load_schedule("scheduling.example.yaml").plan, analyze,
                              listeners={"events": events.append})
    engine, output = _TestTTS(), _TestAudioOutput()
    model = providers.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})

    @asynccontextmanager
    async def chat(*, chat_ctx, tools, **kwargs):
        requests.append((chat_ctx.copy(), llm.ToolContext(tools).parse_function_tools("openai")))
        first = len(requests) == 1

        async def stream():
            if first and mode == "guarded":
                for fragment in ("请提供您的宽带账", "号和新地址，以便查询是否可迁移。"):
                    yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content=fragment))
            elif first and mode != "direct":
                yield llm.ChatChunk(id="request", delta=llm.ChoiceDelta(
                    content="内部说明", tool_calls=[
                        llm.FunctionToolCall(call_id=f"c{i}", name=name, arguments="{}")
                        for i, name in enumerate(["intent", "communication_state", "intent"])
                    ],
                ))
            else:
                yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content="收到。"))

        yield stream()

    monkeypatch.setattr(model, "chat", chat)
    session = agents.AgentSession(
        stt=providers.build_stt("dashscope", {"DASHSCOPE_API_KEY": "test"}),
        tts=engine, llm=model,
        turn_handling={"turn_detection": "stt", "preemptive_generation": {"enabled": False},
                       "endpointing": {"min_delay": 0.0, "max_delay": 0.01}},
    )
    session.output.audio = output
    session.on("speech_created", lambda event: handles.append(event.speech_handle))
    agent = _ScheduledTestAgent(instructions="测试", synthesize=synthesize,
                                wrap_output=wrap_output, scheduler=scheduler)
    agent.transcripts = asyncio.Queue()
    try:
        await session.start(agent=agent)
        agent.transcripts.put_nowait("预算改为150元，能查一下吗？" if mode == "guarded" else "预算改为150元")
        if mode == "interrupt":
            await asyncio.wait_for(tool_started.wait(), 2)
            handles[0].interrupt()
            await asyncio.wait_for(cancelled.wait(), 2)
            assert not engine.segments
        else:
            await asyncio.wait_for(output.flushed.wait(), 2)
            if mode == "guarded":
                assert "".join(engine.segments) == "我无法代查业务，您可以通过官方渠道核实。"
            else:
                assert engine.segments == ["收到。"]
            assert not background.is_set()
            output.finish()
        await asyncio.wait_for(handles[0].wait_for_playout(), 2)
        assert len(requests) == (2 if mode == "tools" else 1)
        assert [t["function"]["name"] for t in requests[0][1]] == ["intent", "communication_state"]
        if mode == "tools":
            ctx, tools = requests[1]
            assert not tools
            answers = [m for m in ctx.items if isinstance(m, llm.FunctionCallOutput)]
            assert [m.call_id for m in answers] == ["c0", "c1", "c2"]
            assert answers[0].output == answers[2].output
            assert "内部意图" in answers[0].output and "简短" in answers[1].output
            assert calls.count(("intent", 1)) == 1
        background.set()
        await asyncio.sleep(0)
        agent.transcripts.put_nowait("就按刚才的")
        await asyncio.wait_for(output.flushed.wait(), 2)
        output.finish()
        await asyncio.wait_for(handles[-1].wait_for_playout(), 2)
        assert len(handles) == 2
        assert [e.turn for e in events if e.kind == "user_turn"] == [1, 2]
        assert calls.count(("needs", 1)) == calls.count(("needs", 2)) == 1
        for history in (session.history, requests[-1][0]):
            if mode == "guarded":
                spoken = "".join(item.text_content or "" for item in history.messages() if item.role == "assistant")
                assert "官方渠道" in spoken and "宽带账号" not in spoken
            assert not any(isinstance(item, (llm.FunctionCall, llm.FunctionCallOutput))
                           for item in history.items)
            for item in history.messages():
                assert "内部意图" not in (item.text_content or "")
                assert "内部说明" not in (item.text_content or "")
        assert not any("known_needs" in (item.text_content or "") for item in session.history.messages())
        state = [item.text_content for item in requests[-1][0].messages()
                 if item.role == "user" and "known_needs" in item.text_content]
        assert bool(state) == (mode != "interrupt")
    finally:
        background.set()
        await scheduler.close()
        await session.aclose()


@pytest.mark.parametrize("fallback", [False, True], ids=["direct", "fallback"])
async def test_scheduled_vad_cancel_stays_within_budget(monkeypatch, record_property, fallback):
    detector = _TestVAD()
    engine = _TestTTS(hold_synthesis=True)
    output = _TestAudioOutput()
    model = providers.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})
    analysis_cancelled = asyncio.Event()
    llm_closed_at = None
    plan = load_schedule("scheduling.example.yaml").plan
    requests = []

    async def analyze(name, snapshot, dependencies):
        try:
            await asyncio.Future()
        finally:
            if name == "needs":
                analysis_cancelled.set()

    @asynccontextmanager
    async def chat(**kwargs):
        nonlocal llm_closed_at
        requests.append(kwargs["chat_ctx"].messages()[0].text_content)
        selecting = fallback and bool(kwargs["tools"])

        async def stream():
            if selecting:
                yield llm.ChatChunk(id="choice", delta=llm.ChoiceDelta(tool_calls=[
                    llm.FunctionToolCall(name="intent", call_id="intent-1", arguments="{}"),
                ]))
                return
            yield llm.ChatChunk(id="stream", delta=llm.ChoiceDelta(content="开头，尚未完成的尾段"))
            await asyncio.Future()

        try:
            yield stream()
        finally:
            if not selecting:
                llm_closed_at = time.perf_counter()

    monkeypatch.setattr(model, "chat", chat)
    scheduler = CallScheduler("call", plan, analyze)
    session = agents.AgentSession(
        stt=providers.build_stt("dashscope", {"DASHSCOPE_API_KEY": "test"}),
        tts=engine, llm=model, vad=detector, aec_warmup_duration=None,
        tts_text_transforms=["filter_emoji"],
        turn_handling={
            "turn_detection": "stt", "preemptive_generation": {"enabled": False},
            "endpointing": {"min_delay": 0.0, "max_delay": 0.01},
            "interruption": {"enabled": True, "mode": "vad", "min_duration": 0.2,
                             "min_words": 0, "resume_false_interruption": False},
        },
    )
    session.output.audio = output
    agent = _ScheduledTestAgent(instructions="测试", synthesize=synthesize,
                                wrap_output=wrap_output, scheduler=scheduler)
    agent.transcripts = asyncio.Queue()
    try:
        await session.start(agent=agent)
        agent.transcripts.put_nowait("继续讲")
        await asyncio.wait_for(output.received.wait(), 2)
        handle = session.current_speech
        assert engine.segments == ["开头，"]
        assert len(requests) == (2 if fallback else 1)
        assert (plan.policy.backup_prompt in requests[-1]) == fallback
        assert not analysis_cancelled.is_set() and llm_closed_at is None
        detected = time.perf_counter()
        detector.active_stream.speech_detected(0.224)
        await asyncio.wait_for(handle.wait_for_playout(), 2)
        await asyncio.wait_for(analysis_cancelled.wait(), 1)
        assert handle.interrupted and not output.buffered
        for label, ended in [
            ("clear_audio", output.cleared_at), ("cancel_llm", llm_closed_at),
            ("cancel_tts", engine.closed_at),
        ]:
            assert ended is not None and 0 <= ended - detected <= 0.050
            record_property(f"{label}_ms", (ended - detected) * 1000)
    finally:
        await scheduler.close()
        await session.aclose()


async def test_playback_cannot_advance_beyond_delivered_audio(caplog):
    sink = _TestAudioOutput()
    output = PlaybackAudioOutput(sink)
    events = []
    output.on("playback_finished", events.append)
    segment = SynthesisSegment("您，好呀")
    segment.add_word("您，好", .02)
    segment.add_word("呀", .04)
    frame = rtc.AudioFrame.create(24_000, 1, 480)
    frame.userdata[PLAYBACK_SEGMENT] = segment
    caplog.set_level("INFO", logger="voice_agent.infrastructure.livekit.audio_output")
    await output.capture_frame(frame)
    output.flush()
    sink.playback_position = .04
    output.clear_buffer()
    assert len(events) == 1
    assert events[0].synchronized_transcript == "您，好"
    assert "played_ms=40.0" in caplog.text
    assert "captured_ms=20.0 cutoff_ms=20.0 punctuation_chars=1" in caplog.text
    assert "您，好" not in caplog.text


@pytest.mark.parametrize("streaming", [True, False], ids=["streaming", "non-streaming"])
async def test_tts_node_synthesizes_all_segments_in_order(streaming: bool) -> None:
    engine = _TestTTS(streaming=streaming)
    session = agents.AgentSession(tts=engine)
    agent = SpeechAgent(instructions="test", synthesize=synthesize, wrap_output=wrap_output)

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
    model = providers.build_llm("dashscope", {"DASHSCOPE_API_KEY": "test"})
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

    caplog.set_level("INFO", logger="voice_agent.infrastructure.livekit.audio_output")
    try:
        await session.start(agent=TestAgent(instructions="test", synthesize=synthesize, wrap_output=wrap_output))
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
    monkeypatch.setattr(providers, "build_stt", lambda *args: None)
    monkeypatch.setattr(providers, "build_tts", lambda *args, **kwargs: engine)
    session = pipeline.create_agent_session(
        vad_instance=detector, env={"DASHSCOPE_API_KEY": "test"}
    )
    session.output.audio = output
    try:
        await session.start(agent=TestAgent(instructions="test", synthesize=synthesize, wrap_output=wrap_output))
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
