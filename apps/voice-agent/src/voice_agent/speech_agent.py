"""按标点分段向 LiveKit 语音合成流提交文本。"""

from __future__ import annotations

from collections.abc import AsyncGenerator, AsyncIterable
from contextlib import aclosing
import re

from livekit import agents, rtc
from livekit.agents import llm, tts
from livekit.agents.types import USERDATA_TIMED_TRANSCRIPT, USERDATA_TTS_STARTED_TIME
from livekit.agents.voice.transcription.filters import filter_markdown

from voice_agent.playback import PLAYBACK_SEGMENT, PlaybackAudioOutput, SynthesisSegment
from voice_agent.scheduling import AgentScheduler, AgentTimeout


_PUNCTUATION = "，。！？；、,.!?;"
# 查看数字后逗号或句点的下一个字符，以保留 1,000 或 3.14 等数字。
_BOUNDARY = re.compile(r"[，。！？；、!?;]|(?<!\d)[,.]|[,.](?=\D)")


async def _speech_segments(text: AsyncIterable[str]) -> AsyncGenerator[str, None]:
    pending = ""
    async for chunk in text:
        scan_from = max(0, len(pending) - 1)
        pending += chunk
        start = 0
        for boundary in _BOUNDARY.finditer(pending, scan_from):
            segment = pending[start : boundary.end()]
            start = boundary.end()
            if segment.strip().rstrip(_PUNCTUATION).strip():
                yield segment
        pending = pending[start:]

    if pending.strip().rstrip(_PUNCTUATION).strip():
        yield pending


async def _segment_chunks(segment: str) -> AsyncGenerator[str, None]:
    yield segment


class SpeechAgent(agents.Agent):
    """主智能体汇总当轮建议，并将完整分段交给 TTS。"""

    def __init__(
        self, *, instructions: str, scheduler: AgentScheduler | None = None, **kwargs
    ) -> None:
        super().__init__(instructions=instructions, **kwargs)
        self._scheduler = scheduler
        self._last_user_id: str | None = None

    async def on_enter(self) -> None:
        output = self.session.output.audio
        if output is not None and not isinstance(output, PlaybackAudioOutput):
            self.session.output.audio = PlaybackAudioOutput(output)

    async def on_exit(self) -> None:
        if self._scheduler is not None:
            await self._scheduler.aclose()

    async def llm_node(
        self, chat_ctx: llm.ChatContext, tools: list[llm.Tool], model_settings: agents.ModelSettings
    ) -> AsyncGenerator[llm.ChatChunk | str | agents.FlushSentinel, None]:
        # 跳过 SDK 附加的系统指令。工具输出触发的续答不属于新一轮。
        latest = next(
            (
                item for item in reversed(chat_ctx.items)
                if not isinstance(item, llm.ChatMessage) or item.role != "system"
            ),
            None,
        )
        if (
            self._scheduler is not None
            and isinstance(latest, llm.ChatMessage)
            and latest.role == "user"
            and latest.id != self._last_user_id
        ):
            self._last_user_id = latest.id
            try:
                advice = await self._scheduler.user_turn(latest.text_content or "")
            except AgentTimeout as timeout:
                # 不再等待模型首字，保留原语音流的打断、字幕和回滚行为。
                yield timeout.backup_prompt
                return
            if advice:
                chat_ctx = chat_ctx.copy()
                guidance = "本轮通话建议（仅供参考）：\n" + "\n".join(advice.values())
                chat_ctx.items.insert(
                    chat_ctx.items.index(latest),
                    llm.ChatMessage(role="system", content=[guidance]),
                )

        stream = agents.Agent.default.llm_node(self, chat_ctx, tools, model_settings)
        async with aclosing(stream):
            async for chunk in stream:
                yield chunk

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: agents.ModelSettings
    ) -> AsyncGenerator[rtc.AudioFrame, None]:
        engine = self.session.tts
        if engine is None:
            raise RuntimeError("SpeechAgent requires a TTS engine")

        adapter = None
        if not engine.capabilities.streaming:
            adapter = tts.StreamAdapter(tts=engine)
            engine = adapter

        try:
            output = self.session.output.audio
            sample_rate = output.sample_rate if output is not None else None
            async with aclosing(_speech_segments(text)) as segments:
                async for segment in segments:
                    spoken_text = "".join(
                        [chunk async for chunk in filter_markdown(_segment_chunks(segment))]
                    )
                    if not spoken_text.strip().rstrip(_PUNCTUATION).strip():
                        continue
                    # LiveKit 的每个 SynthesizeStream 实例只接受一个文本段。
                    segment_frames = self._synthesize_segment(engine, spoken_text, sample_rate)
                    async with aclosing(segment_frames):
                        async for frame in segment_frames:
                            yield frame
        finally:
            if adapter is not None:
                await adapter.aclose()

    async def _synthesize_segment(
        self, engine: tts.TTS, text: str, sample_rate: int | None
    ) -> AsyncGenerator[rtc.AudioFrame, None]:
        segment = SynthesisSegment(text)
        resampler = None
        conn_options = self.session.conn_options.tts_conn_options
        first_provider_segment = None
        synthesis_start = None
        async with engine.stream(conn_options=conn_options) as stream:
            stream.push_text(text)
            stream.end_input()
            async for audio in stream:
                frame = audio.frame
                if first_provider_segment is None:
                    first_provider_segment = audio.segment_id
                    if sample_rate is not None and frame.sample_rate != sample_rate:
                        # SDK 重采样会丢失帧上的段标记，先在此处完成重采样。
                        resampler = rtc.AudioResampler(
                            frame.sample_rate, sample_rate, num_channels=frame.num_channels
                        )
                if audio.segment_id == first_provider_segment:
                    for word in frame.userdata.get(USERDATA_TIMED_TRANSCRIPT, ()):
                        segment.add_word(word)
                synthesis_start = synthesis_start or frame.userdata.get(USERDATA_TTS_STARTED_TIME)
                output_frames = resampler.push(frame) if resampler is not None else (frame,)
                for output_frame in output_frames:
                    if synthesis_start is not None:
                        output_frame.userdata[USERDATA_TTS_STARTED_TIME] = synthesis_start
                    output_frame.userdata[PLAYBACK_SEGMENT] = segment
                    segment.audio_duration += output_frame.duration
                    yield output_frame

        if resampler is not None:
            for frame in resampler.flush():
                if synthesis_start is not None:
                    frame.userdata[USERDATA_TTS_STARTED_TIME] = synthesis_start
                frame.userdata[PLAYBACK_SEGMENT] = segment
                segment.audio_duration += frame.duration
                yield frame
        segment.complete = True
