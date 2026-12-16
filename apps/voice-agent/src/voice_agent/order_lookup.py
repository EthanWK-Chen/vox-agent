"""可打断的工具进度提示与本地查单演示。"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine, Mapping
import logging
import os
from typing import Any

from livekit import agents
from livekit.agents import llm
from livekit.agents.voice import SpeechHandle

logger = logging.getLogger(__name__)
ORDER_PROMPT = "好的，我帮您查一下。"


async def run_with_progress(
    ctx: agents.RunContext, operation: Coroutine[Any, Any, str], prompt: str
) -> str:
    """查询和垫词并行，结果只交回发起调用的这一轮。"""
    job = asyncio.create_task(operation, name="tool-lookup")
    progress: SpeechHandle | None = None

    def on_played(handle: SpeechHandle) -> None:
        if handle.interrupted and not job.done():
            job.cancel()

    def speak_once(_: int) -> SpeechHandle | None:
        nonlocal progress
        if job.done() or ctx.speech_handle.interrupted:
            return None
        logger.info("[Tool] progress tool=%s", ctx.function_call.name)
        progress = ctx.session.say(prompt, allow_interruptions=True, add_to_chat_ctx=False)
        progress.add_done_callback(on_played)
        return progress

    try:
        async with ctx.with_filler(speak_once, delay=0.5):
            await ctx.speech_handle.wait_if_not_interrupted([job])
        if ctx.speech_handle.interrupted:
            raise agents.StopResponse()
        if progress is not None:
            # 等待独立提示的播放句柄，不能等待当前工具所属的整轮回复。
            await progress.wait_for_playout()
            if progress.interrupted or ctx.speech_handle.interrupted:
                raise agents.StopResponse()
        return job.result()
    finally:
        if progress is not None and not progress.done():
            progress.interrupt()
        if not job.done():
            job.cancel()
        await asyncio.gather(job, return_exceptions=True)


async def _demo_lookup(order_id: str) -> str:
    await asyncio.sleep(1)
    status = {"1001": "已发货", "1002": "正在打包"}.get(order_id.strip())
    if status is None:
        return "未找到该演示订单，请客户核对演示单号。"
    return f"演示订单{status}。"


@agents.function_tool(on_duplicate="reject")
async def lookup_order(ctx: agents.RunContext, order_id: str) -> str:
    """客户要求查单并提供单号时直接调用。工具会自动播报等待提示，请勿重复提示。

    回复时说明是演示结果。没有单号时先询问客户，不要猜测订单状态。

    Args:
        order_id: 客户提供的演示订单号。
    """
    return await run_with_progress(ctx, _demo_lookup(order_id), ORDER_PROMPT)


def build_tools(env: Mapping[str, str] | None = None) -> list[llm.FunctionTool]:
    source = os.environ if env is None else env
    enabled = source.get("VOICE_AGENT_DEMO_ORDER_LOOKUP", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ValueError("VOICE_AGENT_DEMO_ORDER_LOOKUP must be true or false")
    return [lookup_order] if enabled == "true" else []
