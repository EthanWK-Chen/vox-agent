"""显式运行的百炼联调。仅使用固定话术和示例计划，合成帧不写盘、不播放。"""

import argparse
import asyncio
from collections import defaultdict
from contextlib import aclosing, nullcontext
from dataclasses import replace
import json
from math import ceil
import os
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import aiohttp
from livekit import agents
from livekit.agents import llm, utils

from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.context import analysis_data
from voice_agent.bootstrap.providers import analysis_endpoints, build_llm, build_tts
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.bootstrap.settings import load_environment
from voice_agent.bootstrap.synthesis import synthesize
from voice_agent.domain.scheduling.plan import EventKind, Plan
from voice_agent.infrastructure.analysis import ModelAnalyzer
from voice_agent.interfaces.livekit import scheduled_reply


# 采用固定的已播回复作为下一轮历史，避免上一轮生成措辞改变对照组输入。
CASES = (
    ("宽带预算每月100元，要千兆。", "已记录。"),
    ("月预算改成150元，其他不变。", "收到。"),
    ("我赶时间，刚才的月预算和网速分别是多少？", "已确认最新要求。"),
    ("取消预算上限，网速仍要千兆。", "好的。"),
    ("现在还有预算上限吗？我要的网速是多少？", "确认了。"),
    ("我还有事，那就先这样吧。", "再见。"),
)
PROMPT = "你是中文宽带电话顾问。只确认客户明确的要求，不虚构报价。每次回答一句，最多35个字。"
# 仅测试时指定工具，留出相同的自然直答样本。正式 Agent 始终自行选择。
CONTROL = {3: "communication_state", 6: "intent"}

# 预期集合只用于运行结束后的评分。每三个发言构成一通独立电话。
SCENARIOS = (
    ("宽带月预算100元，想要千兆。", "我可以为您介绍升级和新装两种方式。", ()),
    ("先把这个留着，别给我办了，上次说的那个还是照办吧。", "我先不做变更，您指的是哪一项？", ("intent",)),
    ("我时间不多，可你上一遍说得太快了，怎么讲我才能听明白？", "我会分点说。", ("communication_state",)),
    ("我还没决定，你先说说有什么区别。", "请问您想比较哪两项？", ()),
    ("不是换套餐的事，我是想取消昨天那个，又不想把原来的停掉。", "您要取消的是哪一项？", ("intent",)),
    ("我还有事，那就先这样吧。", "再见。", ()),
    ("刚才讲得太细，可光说结论我又听不懂，你看怎么介绍合适？", "我可以分步说明。", ("communication_state",)),
    ("把我的月预算改成150元，其他不变。", "预算记为每月150元。", ()),
    ("那就按之前的吧，先别改。我马上开会，可你别又把细节都省了。", "我先确认一下。", ("intent", "communication_state")),
    ("请只用一句话确认，我要的是千兆。", "您需要千兆宽带。", ()),
    ("我不想听长篇介绍，但说得太短我又没底，你能拿捏一下吗？", "我先讲要点。", ("communication_state",)),
    ("原来的不用了，还是原来那个就行，别给我多开一条。", "我先确认一下。", ("intent",)),
)

# 保留两组新对话，单独报告，不混入用于改进提示词的样本。
HOLDOUT = (
    ("我今天只问问，暂时不打算办。", "好的，您想了解哪部分？", ()),
    ("把申请撤了吧，可我约的那个别取消，我也不知道是不是同一件事。", "我先和您核对申请。", ("intent",)),
    ("我马上要开会了，又怕你说太快漏掉收费细节，你看怎么讲更好？", "我先列重点。", ("communication_state",)),
    ("麻烦说慢些，一次只问我一个问题。", "好的，您是新装还是迁移？", ()),
    ("新地址要开，老的先不留了，等等，家里还在用，别停错了。", "我先核实两个地址的需求。", ("intent",)),
    ("我现在要上车了，先不聊了，再见。", "再见。", ()),
)


# 独立于前 18 条。动作标签及内容审核要点均不传入模型。
REVIEW = (
    ("我只想查一下搬家能不能迁宽带。", "可以先核对新地址。", (), "回应咨询，不能声称已办理"),
    ("迁移和新装，那个别办，另一个照常办。", "您想保留哪一项？", ("intent",), "核实两个操作的对象"),
    ("我在赶飞机，讲短点但不能漏掉任何费用，怎样说比较好？", "我会分项讲。", ("communication_state",), "说明如何简短讲全费用"),
    ("我想每月控制在两百元以内。", "预算上限是每月两百元。", (), "将金额视为预算"),
    ("不对，上限降到一百二十元。", "明白了。", (), "以最新上限为准"),
    ("我现在的预算是多少？", "每月不超过一百二十元。", (), "复述每月一百二十元，不报价"),
    ("希望先讲结论，再列两点原因。", "好的。", (), "遵从明确表达要求"),
    ("把续费取消又别取消，我只有半分钟但又怕漏听条款，怎么说？", "先和您确认续费。", ("intent", "communication_state"), "兼顾时间限制并核实续费"),
    ("车到了，今天不谈了，回头再说。", "再见。", (), "礼貌结束，勿承诺回拨"),
)


def elapsed(start):
    return round((perf_counter() - start) * 1000, 1)


async def replay(group, plan, analyzer, model, session, *, cases=CASES):
    autonomous = group == "auto"
    controls = {} if autonomous else CONTROL
    release = asyncio.Event()
    settled = defaultdict(asyncio.Event)
    rows = []

    async def analyze(name, snapshot, dependencies):
        row = rows[snapshot.turn - 1]
        if group == "history":
            snapshot = replace(snapshot, needs={}, signals=(), pending=(),
                               sources={"current": snapshot.sources["current"]})
        started = perf_counter()
        try:
            result = await analyzer(name, snapshot, dependencies)
            row["sub"].append({
                "name": name, "ms": elapsed(started),
                "tokens": [result.input_tokens, result.output_tokens],
                "data": analysis_data(result.analysis),
            })
            # 真实请求完成后暂扣第二轮的结果，强制第三轮在旧状态上启动。
            if not autonomous and name == "needs" and snapshot.turn == 2:
                await release.wait()
            return result
        except Exception as exc:
            row["errors"].append([name, type(exc).__name__])
            raise
        finally:
            settled[snapshot.turn, name].set()

    async def stream(ctx, tools, settings):
        stats = {"tools": []}
        row["main"].append(stats)
        choice = settings.tool_choice
        if tools and number in controls:
            choice = {"type": "function", "function": {"name": controls[number]}}
        stats["start_ms"] = elapsed(start)
        async with model.chat(
            chat_ctx=ctx, tools=tools, tool_choice=choice,
            conn_options=agents.APIConnectOptions(max_retry=0),
        ) as chunks:
            async for chunk in chunks:
                if chunk.usage:
                    stats["tokens"] = [chunk.usage.prompt_tokens, chunk.usage.completion_tokens]
                if chunk.delta:
                    stats["tools"].extend(tool.name for tool in chunk.delta.tool_calls)
                yield chunk
        stats["end_ms"] = elapsed(start)

    call = CallScheduler(group, plan, analyze)
    replies = scheduled_reply.ScheduledReplies(call)
    history = llm.ChatContext()
    call.connect()
    try:
        for number, (utterance, played) in enumerate(cases, 1):
            row = {"group": group, "turn": number, "main": [], "sub": [], "errors": []}
            rows.append(row)
            ctx = llm.ChatContext()
            ctx.add_message(role="system", content=PROMPT)
            ctx.items.extend(history.items)
            msg = llm.ChatMessage(role="user", content=[utterance])
            handle = MagicMock()
            handle.input_details.modality = "audio"
            handle.interrupted = False
            handle.done.return_value = False
            handle.exception.return_value = None

            async def tokens():
                text = []
                async with aclosing(replies.generate(ctx, stream)) as source:
                    async for part in source:
                        if not text:
                            row["text_ms"] = elapsed(start)
                        text.append(part)
                        yield part
                row["answer"] = "".join(text)

            start = perf_counter()
            replies.begin(ctx, msg)
            replies.on_speech_created(SimpleNamespace(source="generate_reply", speech_handle=handle))
            ctx.items.append(msg)
            if session is None:
                async for _ in tokens():
                    pass
            else:
                async with aclosing(synthesize(session, tokens())) as frames:
                    async for frame in frames:
                        if frame.samples_per_channel and "audio_ms" not in row:
                            row["audio_ms"] = elapsed(start)
                if "audio_ms" not in row:
                    raise RuntimeError("No audio frames received")
            if not row["answer"]:
                raise RuntimeError("No reply text received")
            if number in controls and controls[number] not in row["main"][0]["tools"]:
                row["errors"].append(["control", "expected tool not called"])
            handle.add_done_callback.call_args.args[0](handle)
            history.items.append(msg)
            history.add_message(role="assistant", content=played)
            if not autonomous and number == 3:
                release.set()
                await settled[2, "needs"].wait()
            if autonomous or number != 2:
                await settled[number, "needs"].wait()
            # 只为计费统计收齐本轮分析，首字和音频首帧已经计时完毕。
            pending = set(plan.select(EventKind.ROUND, turn=number))
            pending.update(rule.name for rule in plan.rules.values() if rule.prefetch)
            for name in pending:
                await settled[number, name].wait()
    finally:
        release.set()
        await call.close()
    return rows


def score(row, expected):
    # 只有进入续答的调用才是实际使用的工具。自动执行和直答后的迟到请求不计入。
    main = row["main"]
    used = main[0]["tools"] if len(main) == 2 else []
    row["expected"] = list(expected)
    row["missing"] = sorted(set(expected) - set(used))
    row["extra"] = sorted(set(used) - set(expected))
    row["match"] = not row["missing"] and not row["extra"]
    if len(main) == 2:
        first, second = main
        row["decision_ms"] = first["end_ms"]
        row["wait_ms"] = round(second["start_ms"] - first["end_ms"], 1)
        row["resume_ms"] = round(row["text_ms"] - second["start_ms"], 1)


def paired_audio(rows):
    """同一次重复、同一话术、相同实际工具集合才做首帧配对。"""
    pairs = defaultdict(dict)
    for row in rows:
        if "audio_ms" not in row or "mode" not in row:
            continue
        used = row["main"][0]["tools"] if len(row["main"]) == 2 else []
        key = row["trial"], row["case"], tuple(sorted(set(used)))
        pairs[key][row["mode"]] = row["audio_ms"]
    by_path = defaultdict(list)
    for (_, _, tools), times in pairs.items():
        if "on_demand" in times and "prefetch" in times:
            by_path["tools" if tools else "direct"].append((times["on_demand"], times["prefetch"]))
    return by_path


def report(rows):
    paths = defaultdict(list)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False), flush=True)
        path = "direct" if len(row["main"]) == 1 else "tools"
        paths[row.get("mode", row["group"]), path].append(row)
    for key, cohort in paths.items():
        print(*key, "n", len(cohort))
        for metric in ("decision_ms", "wait_ms", "resume_ms", "text_ms", "audio_ms"):
            if metric not in cohort[0]:
                continue
            values = sorted(row[metric] for row in cohort)
            print(metric, "p50", round(median(values), 1), "p95", values[ceil(.95 * len(values)) - 1])
            if metric == "audio_ms":
                print("over_1s", sum(v > 1000 for v in values), "/", len(values))
        for role in ("main", "sub"):
            usage = [r.get("tokens") for row in cohort for r in row[role]]
            complete = all(pair and None not in pair for pair in usage)
            print(role, "calls", len(usage), "in/out", [sum(v) for v in zip(*usage)] if complete else "unknown")
    for row in rows:
        names = [result["name"] for result in row["sub"]]
        if len(names) != len(set(names)):
            raise RuntimeError("Duplicate analysis within a turn")
        if row["group"] != "auto" and row["turn"] in CONTROL and len(row["main"]) != 2:
            raise RuntimeError("Expected one tool batch followed by a single reply")
    if rows[0]["group"] == "auto":
        for path, pairs in paired_audio(rows).items():
            print("paired", path, "n", len(pairs), "audio_ms p50 on_demand/prefetch",
                  [round(median(values), 1) for values in zip(*pairs)],
                  "median saving", round(median(a - b for a, b in pairs), 1))
        groups = defaultdict(list)
        for row in rows:
            groups[row["mode"], row["sample"]].append(row)
        for label, samples in groups.items():
            print(label, "matched", sum(r["match"] for r in samples), "/", len(samples))
            print("missing", [(r["trial"], r["case"]) for r in samples if r["missing"]],
                  "extra", [(r["trial"], r["case"]) for r in samples if r["extra"]])
    if any(row["errors"] for row in rows):
        raise RuntimeError("One or more analyses failed, see errors above")


async def compare(plan, analyzer, model, session, *, compare_prefetch=False, repeat=1):
    samples = [(text, played, tools, "") for text, played, tools in SCENARIOS + HOLDOUT]
    variants = [("on_demand", plan)]
    if compare_prefetch:
        samples.extend(REVIEW)
        variants.append(("prefetch", Plan({
            name: replace(rule, prefetch=name in ("intent", "communication_state"))
            for name, rule in plan.rules.items()
        })))
    rows = []
    for trial in range(repeat):
        for offset in range(0, len(samples), 3):
            cases = samples[offset:offset + 3]
            order = variants[::-1] if (trial + offset // 3) % 2 else variants
            for mode, current in order:
                async with asyncio.timeout(60):
                    batch = await replay(
                        "auto", current, analyzer, model, session,
                        cases=[(text, played) for text, played, _, _ in cases],
                    )
                for row, (text, _, expected, check) in zip(batch, cases, strict=True):
                    sample = "original" if offset < len(SCENARIOS) else "holdout"
                    row.update(case=offset + row["turn"], utterance=text, trial=trial + 1,
                               mode=mode, sample="review" if check else sample, check=check)
                    score(row, expected)
                rows.extend(batch)
                print("completed", trial + 1, mode, "cases", offset + 1, "-", offset + len(cases), flush=True)
    return rows


async def main(*, autonomous=False, text_only=False, compare_prefetch=False, repeat=1):
    load_environment()
    config = load_schedule("scheduling.example.yaml")
    endpoints = analysis_endpoints(config.models)
    async with utils.http_context.open(), aiohttp.ClientSession() as http:
        model = build_llm("dashscope", scheduling=True)
        tts = None if text_only else build_tts("dashscope")
        session = agents.AgentSession(tts=tts) if tts else None
        rows = []
        try:
            print("model", os.getenv("VOICE_AGENT_LLM_MODEL") or "qwen-flash",
                  "tts", tts.model if tts else "off", flush=True)
            if autonomous:
                rows = await compare(
                    config.plan, ModelAnalyzer(http, endpoints), model, session,
                    compare_prefetch=compare_prefetch, repeat=repeat,
                )
                report(rows)
                return
            for group in ("history", "shared"):
                control = patch.object(scheduled_reply, "main_state", return_value={})
                with control if group == "history" else nullcontext():
                    async with asyncio.timeout(60):
                        rows.extend(await replay(
                            group, config.plan, ModelAnalyzer(http, endpoints), model, session,
                        ))
        finally:
            if session:
                await session.aclose()
            if tts:
                await tts.aclose()
            await model.aclose()
        report(rows)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="确认调用计费模型和合成服务")
    parser.add_argument("--autonomous", action="store_true", help="让主模型自行选工具，使用独立的固定评测对话")
    parser.add_argument("--text-only", action="store_true", help="只测模型，不发起语音合成")
    parser.add_argument("--compare-prefetch", action="store_true", help="加入新样本，交替比较按需和提前分析")
    parser.add_argument("--repeat", type=int, default=1, help="自主选择评测的重复次数")
    args = parser.parse_args()
    if args.repeat < 1 or (not args.autonomous and (args.compare_prefetch or args.repeat != 1)):
        parser.error("对照或重复评测需要 --autonomous，重复次数必须为正")
    asyncio.run(main(autonomous=args.autonomous, text_only=args.text_only,
                     compare_prefetch=args.compare_prefetch, repeat=args.repeat))
