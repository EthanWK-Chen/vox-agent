"""用离线模型检查联调脚本。禁止在普通 pytest 中调用外部供应商。"""

from contextlib import asynccontextmanager
from types import SimpleNamespace

from livekit.agents import llm

from live_scheduling import replay, score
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
