"""根据 LiveKit 音频出口的播放位置确认已播文本。"""

from __future__ import annotations

from dataclasses import dataclass, field
import logging
import math

from livekit import rtc
from livekit.agents import utils
from livekit.agents.voice import io

logger = logging.getLogger(__name__)

PLAYBACK_SEGMENT = "vox.playback_segment"


@dataclass(slots=True)
class SynthesisSegment:
    """单次合成的文本及相对于本段音频开头的结束时间。"""

    text: str
    audio_duration: float = 0.0
    complete: bool = False
    _word_ends: list[tuple[float, int]] = field(default_factory=list)
    _alignment_lost: bool = False

    def add_word(self, word: io.TimedString) -> None:
        token = word.strip()
        if not token or self._alignment_lost:
            return
        end_time = word.end_time
        previous_time, previous_index = self._word_ends[-1] if self._word_ends else (0.0, 0)
        candidate = self.text[previous_index:].lstrip()
        if (
            not utils.is_given(end_time)
            or not math.isfinite(end_time)
            or end_time <= 0
            or end_time < previous_time
            or not candidate.startswith(token)
        ):
            self._alignment_lost = True
            return
        end_index = len(self.text) - len(candidate) + len(token)
        self._word_ends.append((end_time, end_index))

    def played_prefix(self, duration: float) -> str:
        if duration <= 0:
            return ""
        # 累加音频帧秒数时允许浮点误差，容差小于一个音频采样周期。
        duration += 1e-9
        if self.complete and self.audio_duration <= duration:
            return self.text
        for word_end, end_index in reversed(self._word_ends):
            if word_end <= duration:
                return self.text[:end_index]
        return ""


class PlaybackAudioOutput(io.AudioOutput):
    """为 LiveKit 提交历史的播放事件提供可验证的文本前缀。"""

    def __init__(self, downstream: io.AudioOutput) -> None:
        super().__init__(
            label="VoxAgent playback",
            next_in_chain=downstream,
            capabilities=io.AudioOutputCapabilities(pause=True),
        )
        assert self.next_in_chain is not None
        self._downstream = self.next_in_chain
        self._captured_duration = 0.0
        self._segments: list[tuple[float, SynthesisSegment]] = []

    @property
    def sample_rate(self) -> int | None:
        return self._downstream.sample_rate

    async def capture_frame(self, frame: rtc.AudioFrame) -> None:
        await self._downstream.capture_frame(frame)
        await super().capture_frame(frame)
        segment = frame.userdata.get(PLAYBACK_SEGMENT)
        if isinstance(segment, SynthesisSegment) and (
            not self._segments or self._segments[-1][1] is not segment
        ):
            self._segments.append((self._captured_duration, segment))
        self._captured_duration += frame.duration

    def flush(self) -> None:
        super().flush()
        self._downstream.flush()

    def clear_buffer(self) -> None:
        self._downstream.clear_buffer()

    def on_playback_finished(
        self,
        *,
        playback_position: float,
        interrupted: bool,
        synchronized_transcript: str | None = None,
    ) -> None:
        if self._segments:
            synchronized_transcript = "".join(
                segment.played_prefix(playback_position - start)
                for start, segment in self._segments
            ).strip()
            logger.info(
                "[Playback] 已确认播报进度 | played_ms=%.1f played_chars=%d interrupted=%s",
                playback_position * 1000,
                len(synchronized_transcript),
                interrupted,
            )
        self._segments.clear()
        self._captured_duration = 0.0
        super().on_playback_finished(
            playback_position=playback_position,
            interrupted=interrupted,
            synchronized_transcript=synchronized_transcript,
        )
