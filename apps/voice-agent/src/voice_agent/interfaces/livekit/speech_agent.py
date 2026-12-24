"""将 Agent 的生命周期与流式节点交给注入的音频适配器。"""

from collections.abc import AsyncGenerator, AsyncIterable, Callable
from contextlib import aclosing

from livekit import agents, rtc
from livekit.agents import llm
from livekit.agents.voice import io

from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.interfaces.livekit.scheduled_reply import ScheduledReplies

Synthesize = Callable[[agents.AgentSession, AsyncIterable[str]], AsyncGenerator[rtc.AudioFrame, None]]


class SpeechAgent(agents.Agent):
    def __init__(
        self, *, instructions: str, synthesize: Synthesize,
        wrap_output: Callable[[io.AudioOutput], io.AudioOutput],
        scheduler: CallScheduler | None = None,
    ) -> None:
        super().__init__(instructions=instructions)
        self._synthesize = synthesize
        self._wrap_output = wrap_output
        self._replies = ScheduledReplies(scheduler) if scheduler is not None else None

    async def on_enter(self) -> None:
        if self._replies:
            self.session.on("speech_created", self._replies.on_speech_created)
        output = self.session.output.audio
        if output is not None:
            self.session.output.audio = self._wrap_output(output)

    async def on_exit(self) -> None:
        if self._replies:
            self.session.off("speech_created", self._replies.on_speech_created)
            self._replies.detach()

    async def on_user_turn_completed(
        self, turn_ctx: llm.ChatContext, new_message: llm.ChatMessage
    ) -> None:
        if self._replies:
            self._replies.begin(turn_ctx, new_message)

    def llm_node(self, chat_ctx: llm.ChatContext, tools: list[llm.Tool],
                 model_settings: agents.ModelSettings):
        if self._replies:
            response = self._replies.generate(chat_ctx, super().llm_node)
            if response is not None:
                return response
        return super().llm_node(chat_ctx, tools, model_settings)

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: agents.ModelSettings
    ) -> AsyncGenerator[rtc.AudioFrame, None]:
        async with aclosing(self._synthesize(self.session, text)) as frames:
            async for frame in frames:
                yield frame
