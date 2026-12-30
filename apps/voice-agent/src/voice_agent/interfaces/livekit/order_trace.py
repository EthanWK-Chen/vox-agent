"""本地演示的主模型流诊断。原始片段只在本次请求内短暂保留。"""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, asynccontextmanager
import re

from livekit.agents import llm

from voice_agent.application.scheduling.call import Reply
from voice_agent.application.scheduling.events import OrderDecision
from voice_agent.domain.conversation.order import CLARIFY, LOOKUP, NOT_QUERIED


_PREFIX_LIMIT = 256
_ModelStream = AsyncGenerator[str | llm.ChatChunk, None]
_TOOLS = (LOOKUP, "intent", "needs", "communication_state")
_SIGNALS = {
    "history_reference": re.compile(r"刚才|之前|上次|前面|已经说过|刚刚"),
    "status_words": re.compile(r"发货|打包|配送|签收|运输|派送|未找到|没有找到"),
    "refusal_words": re.compile(r"无法|不能|无权|不支持|没法|查不了"),
    "number_request": re.compile(r"(?:提供|说出|确认|核对|告诉我|重报).{0,16}(?:单号|哪笔|号码)"),
    "question": re.compile(r"[?？]|吗[。！]?$"),
    "wait_words": re.compile(r"稍等|稍候|我(?:来|帮您|帮你|为您|给您)?(?:查|核对)一下"),
}


class OrderTrace:
    def __init__(self, reply: Reply, step: int, guarded: bool, tools: list[llm.Tool]) -> None:
        self.reply = reply
        self.phase = "resume" if step else "select"
        self.guarded = guarded
        self.offered = tuple(t.info.name for t in tools if t.info.name in _TOOLS)
        self.tools: set[str] = set()
        self.calls = self.ignored = self.chars = 0
        self._prefix = ""

    def observe(self, chunk: str | llm.ChatChunk, *, accept_tools: bool) -> None:
        if isinstance(chunk, str):
            text = chunk
        elif isinstance(chunk, llm.ChatChunk) and chunk.delta:
            for call in chunk.delta.tool_calls or ():
                # 名称也来自模型，未知工具不能原样写入事件。
                self.tools.add(call.name if call.name in _TOOLS else "unknown")
                self.calls += 1
                if not accept_tools:
                    self.ignored += 1
            text = chunk.delta.content
        else:
            return
        if text:
            self.chars += len(text)
            if self.guarded and len(self._prefix) < _PREFIX_LIMIT:
                self._prefix += text[:_PREFIX_LIMIT - len(self._prefix)]

    def _signals(self) -> tuple[str, ...]:
        if not self._prefix:
            return ()
        text = self._prefix.strip()
        signals = [name for name, pattern in _SIGNALS.items() if pattern.search(text)]
        if self.chars > _PREFIX_LIMIT:
            signals.append("truncated")
        elif text:
            snapshot = self.reply.snapshot
            if snapshot.current.text.strip() == text:
                signals.append("input_echo")
            if any(m.role == "assistant" and m.text.strip() == text for m in snapshot.history):
                signals.append("history_match")
        return tuple(signals or ["other"])

    def finish_guarded(self, answer: str, mixed: bool) -> None:
        if self.phase == "resume":
            reason = "mixed_tools" if mixed else "analysis_only"
        elif answer == CLARIFY:
            reason = "unconfirmed_order"
        else:
            reason = "no_tool_selected" if self.chars else "empty_response"
        if answer in (NOT_QUERIED, CLARIFY):
            self.finish("fallback", reason, "clarify" if answer == CLARIFY else "not_queried")
        else:
            self.finish("clarification", reason)

    def finish(self, action: str, reason: str = "none", fallback: str = "none") -> None:
        snapshot = self.reply.snapshot
        if self.calls:
            response = "tools_and_text" if self.chars else "tools"
        else:
            response = "text" if self.chars else "empty"
        self.reply.record_order_decision(OrderDecision(
            phase=self.phase, evidence=self.reply.order_evidence,
            repeated=any(m.role == "user" and m.text == snapshot.current.text for m in snapshot.history),
            offered=self.offered,
            response=response, tools=tuple(sorted(self.tools)), calls=self.calls, ignored=self.ignored,
            action=action, reason=reason, fallback=fallback, text_chars=self.chars,
            draft_signals=self._signals() if action == "fallback" else (),
        ))
        self._prefix = ""


@asynccontextmanager
async def model_response(
    source: _ModelStream, reply: Reply, step: int, guarded: bool, tools: list[llm.Tool],
) -> AsyncIterator[tuple[_ModelStream, OrderTrace | None]]:
    trace = OrderTrace(reply, step, guarded, tools) if reply.orders_enabled else None
    try:
        async with aclosing(source) as chunks:
            yield chunks, trace
    except (asyncio.CancelledError, GeneratorExit):
        if trace:
            trace.finish("cancelled", "stream_closed")
        raise
    except Exception:
        if trace:
            trace.finish("error", "stream_error")
        raise
