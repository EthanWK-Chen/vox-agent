"""用离线模型检查联调脚本。禁止在普通 pytest 中调用外部供应商。"""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from livekit.agents import llm
import pytest

import live_scheduling
from live_scheduling import compare, paired_audio, replay, score
from schedule_comparison import comparison_report, paired_comparison, statistics_for, variants, wait_for_all
from voice_agent.application.scheduling import call as scheduling_call
from voice_agent.application.ports.analysis import Result
from voice_agent.bootstrap.scheduling import load_schedule
from voice_agent.domain.conversation.memory import CommunicationState, Intent, Needs


async def test_auto_probe_never_forces_test_labels_or_blocks_second_turn():
    choices = []
    runs = []

    async def analyze(name, snapshot, dependencies):
        runs.append((snapshot.turn, name))
        return Result({
            "needs": Needs(()),
            "communication_state": CommunicationState(None),
            "intent": Intent((), True),
        }[name])

    @asynccontextmanager
    async def chat(*, chat_ctx, tools, tool_choice, **kwargs):
        choices.append(tool_choice)

        async def stream():
            # 第 3 轮主动选择意图工具，与原受控场景指定的沟通状态工具不同。
            if len(choices) == 3:
                yield llm.ChatChunk(id="request", delta=llm.ChoiceDelta(tool_calls=[
                    llm.FunctionToolCall(call_id="x", name="intent", arguments="{}"),
                ]))
            else:
                yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content="收到。"))

        yield stream()

    rows = await replay(
        "auto", load_schedule("scheduling.example.yaml").plan, analyze,
        SimpleNamespace(chat=chat), None, cases=(("好", "收到。"),) * 3,
    )
    assert choices[:3] == ["auto"] * 3 and len(choices) == 4
    assert runs.count((3, "communication_state")) == runs.count((3, "intent")) == 1
    score(rows[2], ("intent",))
    assert rows[2]["match"] and "audio_ms" not in rows[2]


async def test_probe_finishes_even_when_analyzer_is_never_called_for_rejected_prefetch():
    plan = load_schedule("scheduling.example.yaml").plan
    plan = replace(plan, policy=replace(plan.policy, max_concurrent_tasks=1), rules={
        **plan.rules, "intent": replace(plan.rules["intent"], prefetch=True),
    })
    calls = []

    async def analyze(name, snapshot, dependencies):
        calls.append(name)
        await asyncio.sleep(0)
        return Result(Needs(()))

    @asynccontextmanager
    async def chat(**kwargs):
        async def stream():
            yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content="收到。"))

        yield stream()

    async with asyncio.timeout(1):
        rows = await replay(
            "auto", plan, analyze, SimpleNamespace(chat=chat), None, cases=(("好", "收到。"),),
        )
    assert calls == ["needs"]
    assert rows[0]["answer"] == "收到。"


def test_score_separates_decision_wait_and_resume_and_reports_wrong_role():
    row = {
        "main": [{"tools": ["intent", "intent"], "end_ms": 200}, {"start_ms": 375}],
        "text_ms": 600,
    }
    score(row, ("communication_state",))
    assert not row["match"]
    assert row["missing"] == ["communication_state"]
    assert row["extra"] == ["intent"]
    assert (row["decision_ms"], row["wait_ms"], row["resume_ms"]) == (200, 175, 225)


def test_late_discarded_call_does_not_count_as_a_tool_reply():
    row = {"main": [{"tools": ["intent"]}]}
    score(row, ())
    assert row["match"] and "wait_ms" not in row


def test_paired_audio_respects_trial_and_ignores_tool_order_and_late_calls():
    def row(mode, case, tools, ms, *, trial=1, direct=False):
        main = [{"tools": tools}] + ([] if direct else [{}])
        return dict(mode=mode, case=case, trial=trial, main=main, audio_ms=ms)

    assert paired_audio([
        row("prefetch", 1, ["a", "b"], 800), row("on_demand", 1, ["b", "a"], 1000),
        row("prefetch", 2, ["a"], 900), row("on_demand", 2, ["b"], 900),
        row("prefetch", 3, ["a"], 900), row("on_demand", 3, ["a"], 900, trial=2),
        row("prefetch", 4, ["a"], 500, direct=True), row("on_demand", 4, [], 520, direct=True),
    ]) == {"tools": [(1000, 800)], "direct": [(520, 500)]}


async def test_comparison_alternates_order_and_withholds_annotations(monkeypatch):
    plan = load_schedule("scheduling.example.yaml").plan
    plan = replace(plan, policy=replace(plan.policy, wait_timeout_ms=350))
    runs = []

    async def replay_batch(group, current, analyzer, model, session, *, cases):
        assert group == "auto" and all(len(case) == 2 for case in cases)
        assert current.policy == plan.policy
        assert not current.rules["needs"].prefetch
        assert current.rules["intent"].prefetch == current.rules["communication_state"].prefetch
        runs.append((current.rules["intent"].prefetch, cases))
        return [{"turn": i, "main": [{"tools": []}]} for i in range(1, 4)]

    monkeypatch.setattr(live_scheduling, "replay", replay_batch)
    rows = await compare(plan, None, None, None, compare_prefetch=True, repeat=2)
    assert len(rows) == 108
    assert [mode for mode, _ in runs[:4]] == [False, True, True, False]
    assert [mode for mode, _ in runs[18:22]] == [True, False, False, True]
    for left, right in zip(runs[::2], runs[1::2], strict=True):
        assert left[1] == right[1] and left[0] != right[0]
    assert len([row for row in rows if row["sample"] == "review" and row["check"]]) == 36
    assert not any(rule.prefetch for rule in plan.rules.values())


async def test_controlled_memory_probe_preserves_parallel_analysis_without_changing_example():
    plan = load_schedule("scheduling.example.yaml").plan
    seen = []

    async def analyze(name, snapshot, dependencies):
        if name == "needs":
            seen.append((snapshot.turn, tuple(snapshot.sources)))
            return Result(Needs(()))
        return Result(CommunicationState(None))

    @asynccontextmanager
    async def chat(*, tool_choice, **kwargs):
        async def stream():
            await asyncio.sleep(0)
            if isinstance(tool_choice, dict):
                yield llm.ChatChunk(id="request", delta=llm.ChoiceDelta(tool_calls=[
                    llm.FunctionToolCall(call_id="t3", name="communication_state", arguments="{}"),
                ]))
            else:
                yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content="收到。"))

        yield stream()

    async with asyncio.timeout(2):
        rows = await replay("shared", plan, analyze, SimpleNamespace(chat=chat), None,
                            cases=(("好", "收到。"),) * 3)
    assert seen == [(1, ("current",)), (2, ("current",)), (3, ("current",))]
    assert all(not row["errors"] for row in rows)
    assert plan.rules["needs"].execution_policy == "latest"
    assert plan.execution_timeout_ms("needs") == 3000


def test_three_plans_only_change_scheduling_and_leave_example_untouched():
    original = load_schedule("scheduling.example.yaml").plan
    a, b, c = dict(variants(original)).values()
    assert c is original and c.rules["intent"].cache.enabled
    assert all(not rule.cache.enabled for plan in (a, b) for rule in plan.rules.values())
    assert b.policy == c.policy and b.rules["intent"].required
    assert b.rules["needs"].execution_policy == "latest"
    assert a.rules["needs"].execution_policy == "parallel"
    assert a.execution_timeout_ms("intent") == 60000
    assert a.policy.max_concurrent_tasks >= len(a.rules)
    for name, rule in c.rules.items():
        for plan in (a, b):
            current = plan.rules[name]
            assert current.triggers == rule.triggers and current.prefetch == rule.prefetch
            assert current.depends_on == rule.depends_on and current.on_demand == rule.on_demand


def simulated_model(select, *, resumed=None):
    @asynccontextmanager
    async def chat(*, chat_ctx, tools, tool_choice, **kwargs):
        async def stream():
            if tools:
                assert tool_choice == "auto"
                names = select(chat_ctx)
                if names:
                    yield llm.ChatChunk(id="choice", delta=llm.ChoiceDelta(tool_calls=[
                        llm.FunctionToolCall(name=name, call_id=str(i), arguments="{}")
                        for i, name in enumerate(names)
                    ]))
                    return
            elif resumed is not None:
                resumed.append(chat_ctx.copy())
            yield llm.ChatChunk(id="answer", delta=llm.ChoiceDelta(content="请确认。"))

        yield stream()

    return SimpleNamespace(chat=chat)


async def simulated_analysis(name, snapshot, dependencies):
    return Result({
        "needs": Needs(()),
        "intent": Intent((), True),
        "communication_state": CommunicationState(("简短",)),
    }[name], 10, 2)


async def test_scheduling_comparison_replays_81_turns_rotates_order_and_reports_paths(capsys):
    plan = load_schedule("scheduling.example.yaml").plan
    original = scheduling_call.wait_for_batch

    def choose(ctx):
        # 按已播轮数模拟三种工具集合，不读取评审标签。
        turn = sum(item.role == "assistant" for item in ctx.messages())
        return [(), ("intent",), ("communication_state", "intent")][turn]

    rows = await compare(plan, simulated_analysis, simulated_model(choose), None,
                         compare_scheduling=True)
    assert scheduling_call.wait_for_batch is original
    assert len(rows) == 81
    assert [row["mode"] for row in rows[::3]] == list("ABCBCACAB" * 3)
    for case in range(1, 28):
        samples = [row for row in rows if row["case"] == case]
        assert {row["mode"] for row in samples} == {"A", "B", "C"}
        assert len({row["utterance"] for row in samples}) == 1
    report = comparison_report(rows)
    for mode in "ABC":
        summary = report["groups"][f"{mode}/all"]
        assert summary["rounds"] == 27 and summary["batches"] == 18
        assert summary["main"]["calls"] == 45
        assert summary["sub"]["calls"] == 54
        assert summary["sub"]["input_tokens"] == 540
        assert summary["cache_lookups"] == (16 if mode == "C" else 0)
        assert summary["cache_bypassed"] == (2 if mode == "C" else 0)
        assert summary["cache_hits"] == 0
        assert report["groups"][f"{mode}/direct"]["rounds"] == 9
        assert report["groups"][f"{mode}/normal"]["rounds"] == 18
    for paired in report["vs_A"].values():
        assert paired["paired"] == 27 and paired["within_5_percent"] is None
    live_scheduling.report(rows)
    assert '"unpaired_variant": 0' in capsys.readouterr().out


async def test_slow_analysis_waits_in_original_and_falls_back_in_b_and_c():
    async def analyze(name, snapshot, dependencies):
        if name == "intent":
            await asyncio.sleep(0.65)
        return await simulated_analysis(name, snapshot, dependencies)

    model = simulated_model(lambda ctx: ("intent", "intent"))
    plan = load_schedule("scheduling.example.yaml").plan
    for mode, current in variants(plan):
        wait = wait_for_all if mode == "A" else scheduling_call.wait_for_batch
        with patch.object(scheduling_call, "wait_for_batch", wait):
            row, = await replay("auto", current, analyze, model, None, cases=(("取消吗", "好"),))
        score(row, ("intent",))
        assert row["match"] and len(row["main"]) == 2
        assert len(row["sub"]) == 2
        if mode == "A":
            assert row["path"] == "normal" and row["wait_ms"] >= 650
            assert "overrun_ms" not in row
        else:
            assert row["path"] == "fallback" and row["fallback"] == "all_timeout"
            assert row["overrun_ms"] == pytest.approx(row["wait_ms"] - 500, abs=0.001)
            assert row["stops"] == [["intent", "agent_cancelled", "unused"]]
            assert statistics_for([row])["sub"]["input_tokens"] is None


QUESTION = "请问您要取消哪一项业务？"
CHOICE = "一项取消，另一项保留。"


@pytest.mark.parametrize("budget", [300, 500])
async def test_required_timeout_cannot_seed_cache_on_identical_retry(budget):
    plan = load_schedule("scheduling.example.yaml").plan
    plan = replace(plan, policy=replace(plan.policy, wait_timeout_ms=budget))
    resumed = []
    selections = iter([(), ("intent", "communication_state"), ("intent",), ("intent",)])

    async def analyze(name, snapshot, dependencies):
        if name == "intent" and snapshot.turn == 2:
            await asyncio.sleep(1)
        return await simulated_analysis(name, snapshot, dependencies)

    # 第一轮建立已播历史。三次请求的意图缓存键完全一致。
    model = simulated_model(lambda ctx: next(selections), resumed=resumed)
    rows = await replay("auto", plan, analyze, model, None,
                        cases=(("先说说续费", QUESTION),) + ((CHOICE, QUESTION),) * 3)
    _, slow, retry, hit = rows
    assert slow["states"] == {"intent": "timeout", "communication_state": "success"}
    assert slow["fallback"] == "required_timeout" and budget <= slow["wait_ms"] <= budget + 50
    assert slow["stops"] == [["intent", "agent_cancelled", "unused"]]
    assert [r["lookups"][0]["hit"] for r in rows[1:]] == [False, False, True]
    assert [r["lookups"][0]["reason"] for r in rows[1:]] == ["cold", "cold", "normalized"]
    assert [sum(s["name"] == "intent" for s in r["sub"]) for r in rows[1:]] == [1, 1, 0]
    assert retry["path"] == hit["path"] == "normal"
    assert len(resumed) == 3 and all(len(r["main"]) == 2 for r in rows[1:])
    systems = [ctx.messages()[0].text_content for ctx in resumed]
    for prompt in (plan.policy.backup_prompt, plan.rules["intent"].backup_prompt):
        assert [prompt in text for text in systems] == [True, False, False]
    assert plan.rules["communication_state"].backup_prompt not in systems[0]
    assert any(isinstance(item, llm.FunctionCallOutput) and "简短" in item.output
               for item in resumed[0].items)
    print(f"required timeout {budget} ms: {slow['wait_ms']} ms, retry miss, hit {hit['lookups'][0]['us']} us")


async def test_cached_intent_survives_noncritical_timeout_without_late_replay():
    plan = load_schedule("scheduling.example.yaml").plan
    resumed = []
    selections = iter([(), ("intent",), ("intent", "communication_state")])
    completed = asyncio.Event()

    async def analyze(name, snapshot, dependencies):
        if name == "communication_state":
            await asyncio.sleep(1)
            completed.set()
        return await simulated_analysis(name, snapshot, dependencies)

    model = simulated_model(lambda ctx: next(selections), resumed=resumed)
    rows = await replay("auto", plan, analyze, model, None,
                        cases=(("先说说续费", QUESTION),) + ((CHOICE, QUESTION),) * 2)
    _, cold, mixed = rows
    assert not cold["lookups"][0]["hit"] and mixed["lookups"][0]["hit"]
    assert mixed["states"] == {"intent": "success", "communication_state": "timeout"}
    assert mixed["path"] == "partial" and mixed["fallback"] is None
    assert 500 <= mixed["wait_ms"] <= 550
    assert sorted(s["name"] for s in mixed["sub"]) == ["communication_state", "needs"]
    assert completed.is_set() and not mixed["stops"]
    assert len(resumed) == 2 and len(mixed["main"]) == 2
    assert plan.policy.backup_prompt not in resumed[-1].messages()[0].text_content
    assert any(isinstance(item, llm.FunctionCallOutput) and "needs_clarification" in item.output
               for item in resumed[-1].items)
    print(f"partial wait {mixed['wait_ms']} ms, intent hit {mixed['lookups'][0]['us']} us, background complete")


async def test_repeat_sample_keeps_cache_hits_separate_from_real_executions():
    model = simulated_model(lambda ctx: ("intent",))
    plan = load_schedule("scheduling.example.yaml").plan
    cases = (("第一句", "您好，" + QUESTION), (CHOICE, QUESTION),
             ("一项取消另一项保留！", "请问您要保留哪一项业务？"), (CHOICE, "好"))
    for mode, current in variants(plan)[1:]:
        rows = await replay("auto", current, simulated_analysis, model, None, cases=cases)
        for row in rows:
            score(row, ("intent",))
        report = statistics_for(rows)
        assert report["cache_hits"] == (1 if mode == "C" else 0)
        assert report["cache_hit_normalized"] == (1 if mode == "C" else 0)
        assert report["cache_hit_exact"] == 0
        assert report["cache_hit_rate"] == (0.25 if mode == "C" else None)
        assert report["sub"]["calls"] == (8 if mode == "C" else 9)
        assert ("intent" not in [item["name"] for item in rows[2]["sub"]]) == (mode == "C")
        assert "intent" in [item["name"] for item in rows[3]["sub"]]


@pytest.mark.parametrize("text", ["好", "取消又别取消"])
async def test_repeated_ambiguous_reply_cannot_ignore_different_user_history(text):
    plan = load_schedule("scheduling.example.yaml").plan
    rows = await replay("auto", plan, simulated_analysis, simulated_model(lambda ctx: ("intent",)),
                        None, cases=(("先说说续费", "确认吗？"),) + ((text, "确认吗？"),) * 2)
    assert [r["lookups"][0]["reason"] for r in rows] == ["cold", "cold", "context_changed"]
    assert all(any(s["name"] == "intent" for s in r["sub"]) for r in rows)


async def test_repeated_clarification_after_direct_answer_reuses_only_requested_analysis():
    plan = load_schedule("scheduling.example.yaml").plan
    selections = iter([(), ("intent",), (), ("intent",)])
    model = simulated_model(lambda ctx: next(selections))
    rows = await replay("auto", plan, simulated_analysis, model, None, cases=(
        ("我有续费和维修两件事", "您好，" + QUESTION),
        (CHOICE, QUESTION), (CHOICE, QUESTION), (CHOICE, QUESTION),
    ))
    _, cold, direct, hit = rows
    assert cold["lookups"][0]["reason"] == "cold"
    assert direct["path"] == "direct" and not direct["lookups"]
    assert hit["lookups"][0]["reason"] == "normalized"
    assert sum(s["name"] == "intent" for r in rows for s in r["sub"]) == 1
    assert len(hit["main"]) == 2 and hit["path"] == "normal"
    assert [s["name"] for s in hit["sub"]] == ["needs"]


@pytest.mark.parametrize(("ms", "passed"), [(105, True), (105.1, False)])
def test_direct_audio_gate_uses_paired_samples_only(ms, passed):
    def row(mode, case, audio, used=(), path="direct", trial=1):
        return dict(mode=mode, case=case, trial=trial, audio_ms=audio,
                    utterance=str(case), used=used, path=path)

    pairs = paired_comparison([
        row("A", 1, 100), row("B", 1, ms),
        row("A", 2, 200), row("B", 2, 300, trial=2),
        row("A", 3, 400, ("i", "s"), "normal"), row("B", 3, 450, ("s", "i"), "fallback"),
        row("A", 4, 500, ("i",), "normal"), row("B", 4, 30, ("s",), "partial"),
        row("A", 5, 1000, path="invalid"), row("B", 5, 5),
    ], "B")
    assert pairs["paired"] == 2 and pairs["paired_direct_audio"] == 1
    assert pairs["unpaired_A"] == pairs["unpaired_variant"] == 3
    assert pairs["baseline_p50_ms"] == 100 and pairs["variant_p50_ms"] == ms
    assert pairs["within_5_percent"] is passed
    assert pairs["paired_audio_ms"]["fallback"]["A"]["p50"] == 400
    assert pairs["paired_audio_ms"]["fallback"]["B"]["p95"] == 450


async def test_partial_timeout_keeps_background_usage_and_excludes_invalid_tools_from_scoring():
    plan = load_schedule("scheduling.example.yaml").plan

    async def analyze(name, snapshot, dependencies):
        if name == "communication_state":
            await asyncio.sleep(0.65)
        return await simulated_analysis(name, snapshot, dependencies)

    names = ("intent", "communication_state")
    model = simulated_model(lambda ctx: (*names, "invalid", "intent"))
    row, = await replay("auto", plan, analyze, model, None, cases=(("好", "好"),))
    score(row, names)
    assert row["match"] and row["path"] == "partial"
    assert row["states"] == {"intent": "success", "communication_state": "timeout"}
    report = statistics_for([row])
    assert report["timeout_rate"] == 1 and report["fallback_rate"] == 0
    assert report["sub"]["calls"] == 3 and report["sub"]["input_tokens"] == 30

    model = simulated_model(lambda ctx: ("invalid",))
    invalid, = await replay("auto", plan, analyze, model, None, cases=(("好", "好"),))
    score(invalid, ())
    assert invalid["path"] == "invalid" and not invalid["match"] and "wait_ms" not in invalid
    assert statistics_for([invalid])["timeout_rate"] is None


async def test_full_suite_is_one_pass_with_the_example_plan_and_no_audio(capsys):
    plan = load_schedule("scheduling.example.yaml").plan
    rows = await compare(plan, simulated_analysis, simulated_model(lambda ctx: ()), None, full_suite=True)
    assert [(r["case"], r["trial"]) for r in rows] == [(i, 1) for i in range(1, 28)]
    assert sum(r["sample"] == "review" for r in rows) == 9
    assert all(r["mode"] == "on_demand" and "audio_ms" not in r for r in rows)
    assert not any(r["reply_adjusted"] for r in rows)
    live_scheduling.report(rows)
    assert "on_demand" in capsys.readouterr().out


@pytest.mark.parametrize("suite", [True, "acceptance", "recheck"])
async def test_acceptance_uses_only_new_dialogues_and_hides_labels(suite):
    plan = load_schedule("scheduling.example.yaml").plan
    label = "acceptance" if suite is True else suite
    cases = live_scheduling.ACCEPTANCE_SUITES[label]
    previous = live_scheduling.SCENARIOS + live_scheduling.HOLDOUT + live_scheduling.REVIEW
    previous += live_scheduling.CASES
    if suite == "recheck":
        previous += live_scheduling.ACCEPTANCE
    assert len({case[0] for case in cases}) == 18
    assert not {case[0] for case in previous}.intersection(case[0] for case in cases)
    prompts = []

    def select(ctx):
        prompts.append([msg.text_content for msg in ctx.messages()])
        return ()

    rows = await compare(plan, simulated_analysis, simulated_model(select), None, acceptance=suite)
    assert len(prompts) == len(rows) == 18
    for i, (row, messages) in enumerate(zip(rows, prompts, strict=True)):
        assert row["case"] == i + 1 and row["sample"] == label
        assert row["trial"] == 1 and row["turn"] == i % 3 + 1 and row["mode"] == "on_demand"
        assert row["expected"] == list(cases[i][2]) and row["check"] == cases[i][3]
        assert row["match"] == (not row["expected"]) and "audio_ms" not in row
        assert messages[-1] == cases[i][0]
        assert not any(check in repr(messages) for *_, check in cases)
        assert not any(case[0] in messages for case in cases[:i - i % 3])
        assert all(case[1] in messages for case in cases[i - i % 3:i])


@pytest.mark.parametrize("kwargs", [
    {"repeat": 2}, {"compare_prefetch": True}, {"compare_scheduling": True}, {"full_suite": True},
])
@pytest.mark.parametrize("suite", ["acceptance", "recheck"])
async def test_acceptance_rejects_extra_trials_or_variants_before_any_call(kwargs, suite):
    with pytest.raises(ValueError, match="单次单组"):
        await compare(None, None, None, None, acceptance=suite, **kwargs)
    with pytest.raises(ValueError, match="单次单组"):
        await compare(None, None, None, object(), acceptance=suite)


@pytest.mark.parametrize("resume", [True, False])
async def test_delivery_gap_starts_at_first_visible_chunk_of_answer_request(monkeypatch, resume):
    now = 0.0
    monkeypatch.setattr(live_scheduling, "perf_counter", lambda: now)

    @asynccontextmanager
    async def chat(*, tools, **kwargs):
        async def stream():
            nonlocal now
            if resume and tools:
                yield llm.ChatChunk(id="call", delta=llm.ChoiceDelta(tool_calls=[
                    llm.FunctionToolCall(call_id="x", name="intent", arguments="{}"),
                ]))
                now += .3
                return
            yield llm.ChatChunk(id="blank", delta=llm.ChoiceDelta(content=" "))
            now += .1
            yield llm.ChatChunk(id="a", delta=llm.ChoiceDelta(content="请提供您的账"))
            now += .04
            yield llm.ChatChunk(id="b", delta=llm.ChoiceDelta(content="号。"))

        yield stream()

    plan = load_schedule("scheduling.example.yaml").plan
    row, = await replay("auto", plan, simulated_analysis, SimpleNamespace(chat=chat), None,
                        cases=(("我能查进度吗？", "好的。"),))
    assert row["main"][-1]["first_text_ms"] == (400 if resume else 100)
    assert row["delivery_gap_ms"] == 40
    assert row["reply_adjusted"] and "账号" not in row["answer"]
