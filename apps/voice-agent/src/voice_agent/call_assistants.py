"""本地规则型子智能体和 Worker 默认的星型调度计划。"""

from __future__ import annotations

from collections.abc import Mapping
import logging
import os

from voice_agent.scheduling import DEFAULT_BACKUP_PROMPT, AgentScheduler, CallEvent, Trigger

logger = logging.getLogger(__name__)


async def _availability(event: CallEvent, _: Mapping[str, str]) -> str | None:
    if any(phrase in event.text for phrase in ("不方便接听", "不要再打", "别再打", "不想聊")):
        return "客户可能不方便接听。尊重其意愿，简短确认，避免继续推介。"
    return None


async def _clarity(event: CallEvent, _: Mapping[str, str]) -> str | None:
    if any(phrase in event.text for phrase in ("没听清", "说慢一点", "再说一遍")):
        return "请用更短的句子重复刚才的关键信息。"
    return None


async def _recap(event: CallEvent, _: Mapping[str, str]) -> str:
    return "如仍有未确认的事项，简短核对客户的主要需求，避免重复提问。"


async def _call_clock(event: CallEvent, _: Mapping[str, str]) -> None:
    logger.info(
        "[CallClock] event=%s elapsed_s=%.1f turns=%d",
        event.trigger, event.elapsed_seconds, event.turn,
    )


def build_scheduler(env: Mapping[str, str] | None = None) -> AgentScheduler:
    source = os.environ if env is None else env
    mode = source.get("VOICE_AGENT_CHILD_MODE", "parallel").strip().lower()
    if mode not in ("parallel", "serial"):
        raise ValueError("VOICE_AGENT_CHILD_MODE must be parallel or serial")
    listeners = ("availability", "clarity")
    clock = (("clock",),)
    return AgentScheduler(
        agents={
            "clock": _call_clock,
            "availability": _availability,
            "clarity": _clarity,
            "recap": _recap,
        },
        plans={
            Trigger.CONNECTED: clock,
            Trigger.USER_TURN: (listeners,) if mode == "parallel" else tuple((n,) for n in listeners),
            Trigger.TIMER: clock,
            Trigger.ROUND: (("recap",),),
            Trigger.HANGUP: clock,
        },
        timer_seconds=float(source.get("VOICE_AGENT_TIMER_SECONDS", "30")),
        every_turns=int(source.get("VOICE_AGENT_EVERY_TURNS", "3")),
        timeout_ms=int(source.get("VOICE_AGENT_CHILD_TIMEOUT_MS", "500")),
        backup_prompt=source.get("VOICE_AGENT_BACKUP_PROMPT", DEFAULT_BACKUP_PROMPT),
        cacheable=frozenset(listeners),
        cache_ttl_seconds=float(source.get("VOICE_AGENT_CACHE_TTL_SECONDS", "30")),
    )
