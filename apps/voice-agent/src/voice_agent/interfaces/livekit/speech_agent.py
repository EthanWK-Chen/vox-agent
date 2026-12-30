"""将 Agent 的生命周期与流式节点交给注入的音频适配器。"""

from collections.abc import AsyncGenerator, AsyncIterable, Callable
from contextlib import aclosing

from livekit import agents, rtc
from livekit.agents import llm
from livekit.agents.voice import io

from voice_agent.application.ports.orders import ORDER_AUDIO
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
        self._replies = ScheduledReplies(scheduler, self._prepare_prompt) if scheduler is not None else None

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
            response = self._replies.generate(chat_ctx, super().llm_node, model_settings)
            if response is not None:
                return response
        return super().llm_node(chat_ctx, tools, model_settings)

    async def _prepare_prompt(self, prompt: str) -> list[rtc.AudioFrame]:
        # 仅暂存本轮的一个短句。合成失败时 SDK 尚未收到文字，不会取消结论或误写历史。
        async def sentence():
            yield prompt

        async with aclosing(self._synthesize(self.session, sentence())) as frames:
            prepared = [frame async for frame in frames]
        if not prepared:
            raise RuntimeError("empty prompt audio")
        return prepared

    async def tts_node(
        self, text: AsyncIterable[str], model_settings: agents.ModelSettings
    ) -> AsyncGenerator[rtc.AudioFrame, None]:
        order = self._replies.order_audio(model_settings) if self._replies else None
        if order and order[1]:
            async for _ in text:
                pass  # 已合成的提示只交付一次，不重复请求供应商。
            order[1][0].userdata[ORDER_AUDIO] = order[0]
            for frame in order[1]:
                yield frame
            return
        async with aclosing(self._synthesize(self.session, text)) as frames:
            async for frame in frames:
                if order:
                    frame.userdata[ORDER_AUDIO] = order[0]
                    order = None
                yield frame
