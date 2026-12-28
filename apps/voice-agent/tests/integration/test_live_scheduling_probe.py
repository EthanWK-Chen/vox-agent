"""用离线模型检查联调脚本。禁止在普通 pytest 中调用外部供应商。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

from livekit.agents import llm

import live_scheduling
from live_scheduling import compare, paired_audio, replay, score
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
    runs = []

    async def replay_batch(group, current, analyzer, model, session, *, cases):
        assert group == "auto" and all(len(case) == 2 for case in cases)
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
