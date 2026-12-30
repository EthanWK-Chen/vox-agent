"""绑定 Worker 回调，按房间创建独立的会话与语音代理。"""

import asyncio
from functools import partial
import logging
import os

import aiohttp
from livekit import agents
from livekit.agents import vad

from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.orders import OrderQueries
from voice_agent.application.session.start_session import start_session
from voice_agent.bootstrap.pipeline import create_agent_session
from voice_agent.bootstrap.providers import analysis_endpoints, load_vad
from voice_agent.bootstrap.scheduling import ModelConfig, load_schedule
from voice_agent.bootstrap.settings import DEFAULT_LIVEKIT_WS_URL
from voice_agent.bootstrap.synthesis import synthesize, wrap_output
from voice_agent.domain.conversation.order import PROMPTS
from voice_agent.domain.scheduling.plan import Plan, Rule, SchedulePolicy
from voice_agent.infrastructure.analysis import ModelAnalyzer
from voice_agent.infrastructure.demo_orders import demo_order_lookup
from voice_agent.infrastructure.livekit.session import LiveKitSession
from voice_agent.infrastructure.observability.telemetry import (
    attach_session_telemetry,
    log_metadata_parsed,
    log_room_joined,
    log_runtime_event,
    log_schedule_summary,
)
from voice_agent.interfaces.livekit.entrypoint import join_room
from voice_agent.interfaces.livekit.speech_agent import SpeechAgent

logger = logging.getLogger(__name__)


def _demo_prompts() -> tuple[str, ...]:
    enabled = os.environ.get("VOICE_AGENT_DEMO_ORDER_LOOKUP", "false").strip().lower()
    if enabled not in {"true", "false"}:
        raise ValueError("VOICE_AGENT_DEMO_ORDER_LOOKUP must be true or false")
    if enabled == "false":
        return ()
    raw = os.environ.get("VOICE_AGENT_DEMO_ORDER_PROMPTS")
    if raw is None:
        return PROMPTS
    prompts = tuple(dict.fromkeys(part.strip() for part in raw.split("|")))
    if any(not part or len(part) > 32 or not any(c.isalpha() for c in part) for part in prompts):
        raise ValueError("VOICE_AGENT_DEMO_ORDER_PROMPTS expects short phrases of up to 32 characters")
    return prompts


def prewarm(
    proc: agents.JobProcess, *, rules: tuple[Rule, ...] = (),
    policy: SchedulePolicy = SchedulePolicy(),
    models: dict[str, ModelConfig] | None = None,
    order_prompts: tuple[str, ...] = (),
) -> None:
    """在 Worker 进程中预加载本地 CPU 版 Silero VAD，缩短入房耗时。"""
    if models is not None:
        plan = Plan({rule.name: rule for rule in rules}, policy)
        proc.userdata["schedule"] = plan, analysis_endpoints(models)
    if order_prompts:
        proc.userdata["order_prompts"] = order_prompts
    proc.userdata["vad"] = load_vad()
    logger.info("[Prewarm] Silero VAD 模型预热完成")


async def entrypoint(ctx: agents.JobContext) -> None:
    """连接房间并解析外呼话术，启动全双工语音会话并播报开场白。"""
    room = await join_room(ctx)
    log_room_joined(room_name=room.name, job_id=ctx.job.id, connect_ms=room.connect_ms)
    log_metadata_parsed(room_name=room.name, script=room.script)

    prewarmed_vad = ctx.proc.userdata.get("vad")
    vad_instance = prewarmed_vad if isinstance(prewarmed_vad, vad.VAD) else None
    schedule = ctx.proc.userdata.get("schedule")
    session = create_agent_session(
        vad_instance=vad_instance,
        voice_override=room.script.voice,
        **({"scheduling": True} if schedule else {}),
    )
    attach_session_telemetry(session, room_name=room.name)

    async def start(scheduler: CallScheduler | None = None) -> None:
        agent = SpeechAgent(
            instructions=room.script.system_prompt, synthesize=synthesize, wrap_output=wrap_output,
            scheduler=scheduler,
        )
        await start_session(
            LiveKitSession(ctx, room.name, session, agent),
            room.script,
            wait_for_caller=room.wait_for_caller,
            lifecycle=scheduler,
        )

    if schedule is None:
        await start()
        return

    plan, endpoints = schedule
    http = aiohttp.ClientSession()
    events = RuntimeEvents(ctx.job.id, (log_runtime_event,))
    prompts = ctx.proc.userdata.get("order_prompts")
    scheduler = CallScheduler(
        ctx.job.id, plan, ModelAnalyzer(http, endpoints), events=events,
        orders=OrderQueries(demo_order_lookup, prompts=prompts) if prompts else None,
    )
    closing: asyncio.Task | None = None

    async def release(stopped: asyncio.Task) -> None:
        try:
            await asyncio.gather(startup, return_exceptions=True)
            await stopped
        finally:
            await http.close()
            session.off("close", on_close)
            if scheduler.summary is not None:
                try:
                    await asyncio.to_thread(log_schedule_summary, scheduler.summary)
                except Exception as exc:
                    logger.warning("[Schedule] summary_error=%s", type(exc).__name__)

    def on_close(*_) -> None:
        nonlocal closing
        if closing is None:
            closing = asyncio.create_task(release(scheduler.close()))
            if not startup.done() and startup is not asyncio.current_task():
                startup.cancel()

    async def shutdown() -> None:
        on_close()
        await asyncio.shield(closing)

    startup = asyncio.create_task(start(scheduler))
    session.on("close", on_close)
    ctx.add_shutdown_callback(shutdown)
    try:
        await startup
    except asyncio.CancelledError:
        already_closing = closing is not None
        await shutdown()
        if not already_closing:
            raise
    except Exception:
        await shutdown()
        raise


def build_worker_options() -> agents.WorkerOptions:
    """为已配置的 LiveKit WebSocket 地址构建 ``WorkerOptions``。"""
    ws_url = (
        os.environ.get("LIVEKIT_URL", "").strip()
        or os.environ.get("LIVEKIT_WS_URL", "").strip()
        or DEFAULT_LIVEKIT_WS_URL
    )
    schedule = load_schedule(os.environ.get("VOICE_AGENT_SCHEDULE_PATH"))
    prompts = _demo_prompts()
    setup = prewarm
    if schedule is not None or prompts:
        plan = schedule.plan if schedule else Plan({})
        models = dict(schedule.models) if schedule else {}
        analysis_endpoints(models)  # 接收任务前检查所有启用角色所需的密钥。
        # Windows 子进程只接收可序列化的规则与模型描述，不传递客户端或密钥。
        setup = partial(
            prewarm, rules=tuple(plan.rules.values()),
            policy=plan.policy, models=models, order_prompts=prompts,
        )
    logger.info("[OrderDemo] enabled=%s", "true" if prompts else "false")
    return agents.WorkerOptions(
        entrypoint_fnc=entrypoint,
        prewarm_fnc=setup,
        ws_url=ws_url,
        api_key=os.environ.get("LIVEKIT_API_KEY") or None,
        api_secret=os.environ.get("LIVEKIT_API_SECRET") or None,
    )
