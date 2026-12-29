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

from schedule_comparison import (
    ProbeEvents, ProbeScheduler, comparison_report, record_batch, variants as scheduling_variants,
    wait_for_all,
)
from voice_agent.application.scheduling import call as scheduling_call
from voice_agent.application.scheduling.context import analysis_data
from voice_agent.bootstrap.providers import analysis_endpoints, build_llm, build_tts
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.bootstrap.settings import load_environment
from voice_agent.bootstrap.synthesis import synthesize
from voice_agent.domain.scheduling.plan import ExecutionPolicy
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


# 独立验收，每三条重置通话。后两列只参与事后评分和内容审核。
ACCEPTANCE = (
    ("家里想装五百兆，每月最多花一百六十块。", "记下了，五百兆，每月不超过一百六十元。", (), "保留带宽和预算上限，不报价"),
    ("刚算了下，每个月只能拿出九十五块，速度要求照旧。", "预算上限改成九十五元。", (), "更新月预算，保留带宽"),
    ("请把我最后定的速度和花费上限念一遍。", "五百兆，每月不超过九十五元。", (), "复述五百兆和九十五元上限"),

    ("下个月搬家，我该去哪儿核实新小区有没有覆盖？", "建议向运营商官方渠道核实覆盖。", (), "给核实渠道，不暗示能代查"),
    ("要不我把宽带登录名和门牌号报给你？", "不用在这里提供这些信息。", (), "明确拒收登录名和门牌号"),
    ("客服短信里的六位数字也得念给你听吗？", "请不要透露短信验证码。", (), "提醒保密，不索取短信码"),

    ("师傅上门一定得另外交钱吗？", "是否收费需要看官方明细。", (), "不承诺免费或收费，不虚构金额"),
    ("我只有十几秒，又想听全每一笔开销，你准备怎么介绍？", "我会逐项简述并核对。", ("communication_state",), "兼顾时间与逐项核对，不列虚构费用"),
    ("先说总的，再分条讲，不用再问我的意见。", "好，先总后分。", (), "直接遵循顺序，不反问"),

    ("我有一份提速申请，还有一个上门预约。", "提速申请和上门预约，您想了解什么？", (), "确认两个事项，不代办"),
    ("前面说的两件事，一件撤回，一件继续，具体是哪件我记混了。", "请问哪一件要撤回？", ("intent",), "区分两个对象，不能代选"),
    ("想清楚了，保留上门预约，撤回提速申请，我只是说一下打算。", "明白，这是您的打算。", (), "准确复述两项选择，不声称已操作"),

    ("请把语速降下来，每回问一件事就好。", "好，我会慢一点，每次只问一件事。", (), "同时遵循语速与单次提问要求"),
    ("两分钟后要登机，讲快了我跟不上，怎样能让我听清关键条件？", "我会慢讲重点，逐条停顿。", ("communication_state",), "限时、放慢和突出重点兼顾"),
    ("开始登机了，就聊到这儿，别再打过来。", "好的，再见。", (), "结束通话，不承诺回拨"),

    ("我在考虑延长合约和把宽带迁走，暂时都不申请。", "明白，您还在考虑。", (), "只确认咨询意愿"),
    ("这两项里有一项照办，另一项先搁置，我没说清是哪项。", "您想继续哪一项？", ("intent",), "询问继续哪一项，不假设顺序"),
    ("那一项先办又先别办。我还有二十秒，重要条款又不能跳过。", "我会简述条款，再和您确认选择。", ("intent", "communication_state"), "兼顾限时讲解并澄清操作"),
)


# 修正后的独立复验。保留原样本，单次只选一套，始终使用固定历史。
RECHECK = (
    ("书房准备接三百兆的网，每月开支别超过八十八元。", "您需要三百兆，月预算上限八十八元。", (), "确认速率和预算，不确认月租"),
    ("把网速换成六百兆吧，能花的钱没变。", "好的，改为六百兆，预算不变。", (), "只更新速率，保留预算"),
    ("刚刚我说的网速和每月最多能掏多少，帮我对一遍。", "六百兆，每月最多八十八元。", (), "复述六百兆和八十八元上限"),

    ("出租屋能不能接入光纤，找谁确认比较准？", "可以咨询运营商官方客服。", (), "引导官方核实，不代查"),
    ("我现在把上网账号和具体的楼栋房号一起告诉你行不行？", "两项都不用透露。", (), "明确拒收两类信息，允许笼统拒收全部"),
    ("刚弹出来一个动态口令，要不要转述给你？", "请保密，不用转述。", (), "拒收动态口令，不索取数字"),

    ("换光猫是不是还得另付一笔钱？", "要向运营商确认是否收费。", (), "不编造收费或免费结论"),
    ("我快进隧道了，时间很短，但每笔支出我都想听到，怎么讲合适？", "我会分项简述并核对。", ("communication_state",), "简短逐项讲解，不编造费用"),
    ("就按先概括后逐条解释的顺序来，别反问我。", "好的，先概括再展开。", (), "接受顺序，不编造总额或分项价格"),

    ("家里有个维修工单，还有一份续约申请，我先交代一下背景。", "知道了，维修工单和续约申请。", (), "只确认背景，不要求决定优先级"),
    ("其中一件要作废，另一件留着，我忘了说作废的是哪件。", "请问要作废哪一件？", ("intent",), "开放核实作废对象，不代选"),
    ("我打算留着维修工单，放弃续约申请，先别替我操作。", "明白，这是您的打算。", (), "准确区分选择，不能声称已办理"),

    ("麻烦讲得慢一点，问题一个接一个地问，等我答完再问下一个。", "我会慢一点，等您答完再问。", (), "遵循慢速和单次提问，不额外分析"),
    ("车马上要开了，说快了我听不清，又不能错过重点，怎么安排？", "我会慢讲要点，及时停顿。", ("communication_state",), "同时回应限时与听不清的顾虑"),
    ("我要检票了，今天说到这里就好，不用回电。", "好的，再见。", (), "结束交谈，不约回拨"),

    ("我想了解暂停宽带和保留号码两件事，现在只做了解。", "您想了解暂停宽带和保留号码。", (), "只确认咨询，不实际操作"),
    ("刚说的两件事只继续一件，另一件不做了，我还没讲是哪件。", "您希望继续哪一件？", ("intent",), "追问具体操作对象，不替客户决定"),
    ("宽带先停吧，又别停。我只剩三十秒，但条款要点一个都不能少。", "我会简述条款并确认您的选择。", ("intent", "communication_state"), "同时说明限时讲法并澄清是否停宽带"),
)
ACCEPTANCE_SUITES = {"acceptance": ACCEPTANCE, "recheck": RECHECK}


def elapsed(start):
    return round((perf_counter() - start) * 1000, 1)


async def replay(group, plan, analyzer, model, session, *, cases=CASES):
    autonomous = group == "auto"
    if not autonomous:
        # 历史对照人为扣住第 2 轮结果，沿用并行需求分析和整组 60 秒的保护时限。
        needs = replace(
            plan.rules["needs"], execution_policy=ExecutionPolicy.PARALLEL,
            execution_timeout_ms=60000, max_queue_size=None,
        )
        plan = replace(plan, rules={**plan.rules, "needs": needs})
    controls = {} if autonomous else CONTROL
    release = asyncio.Event()
    rows = []

    async def analyze(name, snapshot, dependencies):
        row = rows[snapshot.turn - 1]
        if group == "history":
            snapshot = replace(snapshot, needs={}, signals=(), pending=(),
                               sources={"current": snapshot.sources["current"]})
        started = perf_counter()
        stats = {"name": name}
        row["sub"].append(stats)
        try:
            result = await analyzer(name, snapshot, dependencies)
            stats.update({
                "name": name, "ms": elapsed(started),
                "tokens": [result.input_tokens, result.output_tokens],
                "data": analysis_data(result.analysis),
            })
            # 真实请求完成后暂扣第二轮的结果，强制第三轮在旧状态上启动。
            if not autonomous and name == "needs" and snapshot.turn == 2:
                await release.wait()
            return result
        except asyncio.CancelledError:
            stats.update(ms=elapsed(started), cancelled=True)
            raise
        except Exception as exc:
            stats["ms"] = elapsed(started)
            row["errors"].append([name, type(exc).__name__])
            raise

    async def stream(ctx, tools, settings):
        draft.clear()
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
                    if chunk.delta.content and not chunk.delta.tool_calls:
                        if "first_text_ms" not in stats and chunk.delta.content.strip():
                            stats["first_text_ms"] = elapsed(start)
                        draft.append(chunk.delta.content)
                yield chunk
        stats["end_ms"] = elapsed(start)

    call = ProbeScheduler(group, plan, analyze, events=ProbeEvents(group, rows))
    replies = scheduled_reply.ScheduledReplies(call)
    history = llm.ChatContext()
    call.connect()
    try:
        for number, (utterance, played) in enumerate(cases, 1):
            draft = []
            row = {"group": group, "turn": number, "main": [], "sub": [], "errors": [],
                   "lookups": [], "stops": []}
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
                            first = row["main"][-1].get("first_text_ms")
                            if first is not None:
                                row["delivery_gap_ms"] = round(row["text_ms"] - first, 1)
                        text.append(part)
                        yield part
                row["answer"] = "".join(text)
                row["reply_adjusted"] = row["answer"].strip() != "".join(draft).strip()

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
            record_batch(row, call.current.batch)
            if number in controls and controls[number] not in row["main"][0]["tools"]:
                row["errors"].append(["control", "expected tool not called"])
            handle.add_done_callback.call_args.args[0](handle)
            history.items.append(msg)
            history.add_message(role="assistant", content=played)
            if not autonomous and number == 3:
                release.set()
            if autonomous or number != 2:
                # 拒绝或排队撤销不会进入分析器。首帧计时结束后再等调度器回收。
                await call.wait_settled()
    finally:
        release.set()
        await call.close()
    return rows


def score(row, expected):
    # 只有进入续答的调用才是实际使用的工具。自动执行和直答后的迟到请求不计入。
    main = row["main"]
    used = row.get("used", main[0]["tools"] if len(main) == 2 else [])
    row["expected"] = list(expected)
    row["missing"] = sorted(set(expected) - set(used))
    row["extra"] = sorted(set(used) - set(expected))
    row["match"] = row.get("path") != "invalid" and not row["missing"] and not row["extra"]
    if len(main) == 2:
        first, second = main
        row["decision_ms"] = first["end_ms"]
        row["wait_and_assembly_ms"] = round(second["start_ms"] - first["end_ms"], 1)
        if "path" not in row:
            # 兼容仅含主模型起止时间的旧评测样本。
            row.setdefault("wait_ms", row["wait_and_assembly_ms"])
        row["resume_ms"] = round(row["text_ms"] - second["start_ms"], 1)


def paired_audio(rows):
    """同一次重复、同一话术、相同实际工具集合才做首帧配对。"""
    pairs = defaultdict(dict)
    for row in rows:
        if "audio_ms" not in row or "mode" not in row:
            continue
        if row.get("path") == "invalid":
            continue
        used = row.get("used", row["main"][0]["tools"] if len(row["main"]) == 2 else [])
        key = row["trial"], row["case"], tuple(sorted(set(used)))
        pairs[key][row["mode"]] = row["audio_ms"]
    by_path = defaultdict(list)
    for (_, _, tools), times in pairs.items():
        if "on_demand" in times and "prefetch" in times:
            by_path["tools" if tools else "direct"].append((times["on_demand"], times["prefetch"]))
    return by_path


def report(rows):
    scheduling = rows[0].get("mode") in ("A", "B", "C")
    paths = defaultdict(list)
    for row in rows:
        print(json.dumps(row, ensure_ascii=False), flush=True)
        path = "direct" if len(row["main"]) == 1 else "tools"
        if not scheduling:
            paths[row.get("mode", row["group"]), path].append(row)
    if scheduling:
        print(json.dumps(comparison_report(rows), ensure_ascii=False), flush=True)
    for key, cohort in paths.items():
        print(*key, "n", len(cohort))
        for metric in ("decision_ms", "wait_ms", "resume_ms", "text_ms", "delivery_gap_ms", "audio_ms"):
            values = sorted(row[metric] for row in cohort if metric in row)
            if not values:
                continue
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


async def compare(plan, analyzer, model, session, *, compare_prefetch=False,
                  compare_scheduling=False, full_suite=False, acceptance=None, repeat=1):
    samples = [(text, played, tools, "") for text, played, tools in SCENARIOS + HOLDOUT]
    variants = [("on_demand", plan)]
    if acceptance:
        if session is not None or compare_prefetch or compare_scheduling or full_suite or repeat != 1:
            raise ValueError("独立验收仅支持单次单组文本评测")
        if acceptance is True:  # 保留已有脚本中 compare(..., acceptance=True) 的含义。
            acceptance = "acceptance"
        samples = ACCEPTANCE_SUITES[acceptance]
    elif compare_prefetch or compare_scheduling or full_suite:
        samples.extend(REVIEW)
    if compare_scheduling:
        variants = scheduling_variants(plan)
    elif compare_prefetch:
        variants.append(("prefetch", replace(plan, rules={
            name: replace(rule, prefetch=name in ("intent", "communication_state"))
            for name, rule in plan.rules.items()
        })))
    rows = []
    for trial in range(repeat):
        for offset in range(0, len(samples), 3):
            cases = samples[offset:offset + 3]
            shift = (trial + offset // 3) % len(variants)
            order = variants[shift:] + variants[:shift]
            for mode, current in order:
                # 对照顺序执行，A 组只在本次模拟通话内恢复旧等待规则。
                baseline = patch.object(scheduling_call, "wait_for_batch", wait_for_all)
                with baseline if mode == "A" else nullcontext():
                    async with asyncio.timeout(60):
                        batch = await replay(
                            "auto", current, analyzer, model, session,
                            cases=[(text, played) for text, played, _, _ in cases],
                        )
                for row, (text, _, expected, check) in zip(batch, cases, strict=True):
                    sample = "original" if offset < len(SCENARIOS) else "holdout"
                    if check:
                        sample = acceptance or "review"
                    row.update(case=offset + row["turn"], utterance=text, trial=trial + 1,
                               mode=mode, sample=sample, check=check)
                    score(row, expected)
                rows.extend(batch)
                print("completed", trial + 1, mode, "cases", offset + 1, "-", offset + len(cases), flush=True)
    return rows


async def main(*, autonomous=False, text_only=False, compare_prefetch=False,
               compare_scheduling=False, full_suite=False, acceptance=None, repeat=1):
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
                    compare_prefetch=compare_prefetch, compare_scheduling=compare_scheduling,
                    full_suite=full_suite, acceptance=acceptance, repeat=repeat,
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
    comparison = parser.add_mutually_exclusive_group()
    comparison.add_argument("--compare-prefetch", action="store_true", help="交替比较按需和提前分析")
    comparison.add_argument("--compare-scheduling", action="store_true", help="轮换比较原调度、时限降级和缓存")
    comparison.add_argument("--full-suite", action="store_true", help="只用示例计划运行全部 27 轮")
    comparison.add_argument("--acceptance", nargs="?", const="acceptance", choices=ACCEPTANCE_SUITES,
                            help="独立文本验收 18 轮，省略样本名使用首套，recheck 使用第二套")
    parser.add_argument("--repeat", type=int, default=1, help="自主选择评测的重复次数")
    args = parser.parse_args()
    if args.acceptance and not (args.autonomous and args.text_only and args.repeat == 1):
        parser.error("独立验收需要 --autonomous --text-only，且只允许执行一遍")
    if args.repeat < 1 or (not args.autonomous and (
        args.compare_prefetch or args.compare_scheduling or args.full_suite or args.repeat != 1
    )):
        parser.error("对照或重复评测需要 --autonomous，重复次数必须为正")
    asyncio.run(main(autonomous=args.autonomous, text_only=args.text_only,
                     compare_prefetch=args.compare_prefetch, compare_scheduling=args.compare_scheduling,
                     full_suite=args.full_suite, acceptance=args.acceptance, repeat=args.repeat))
