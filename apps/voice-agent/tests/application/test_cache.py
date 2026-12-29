"""通话内 KV 的匹配、过期及容量边界，全部使用内存数据。"""

from dataclasses import replace

import pytest

from voice_agent.application.scheduling.cache import AnalysisCache
from voice_agent.application.scheduling.context import cache_key, model_input
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.domain.conversation.memory import (
    CallMemory, Change, CommunicationState, Intent, Message, Needs,
)
from voice_agent.domain.scheduling.plan import CachePolicy, Plan, Rule, SchedulePolicy


INTENT = ("utterance", "last_assistant_message")
NEEDS = ("utterance", "history", "known_needs")
STATE = ("utterance", "history", "previous_signals")
ANSWER = Intent(("保留",), False)


def snapshot(turn=1, text="好", history=()):
    return CallMemory().snapshot(turn, Message(f"user-{turn}", "user", text), history)


class Notices(RuntimeEvents):
    def __init__(self):
        super().__init__("test")
        self.records = []

    def publish(self, kind, turn, task_id, **details):
        self.records.append((kind, turn, task_id, details))


def cache_for(*, limit=100, ttl=0, clock=lambda: 0.0):
    plan = Plan({
        "intent": Rule("intent", cache=CachePolicy(True, INTENT, ttl)),
        "needs": Rule("needs", cache=CachePolicy(True, NEEDS)),
        "communication_state": Rule("communication_state", cache=CachePolicy(True, STATE)),
        "disabled": Rule("disabled"),
    }, SchedulePolicy(max_entries=limit))
    events = Notices()
    return AnalysisCache(plan, events, clock), events


def test_intent_uses_exact_confirmed_text_and_distinguishes_absent_history():
    def key(text, assistant, earlier="原套餐"):
        history = [Message("u", "user", earlier)]
        if assistant is not None:
            history.append(Message("a", "assistant", assistant))
        history.append(Message("tail", "user", "补充"))
        return cache_key("intent", INTENT, snapshot(text=text, history=tuple(history)), {})

    first = key("好", "要取消吗？")
    assert first != key("好", "要取消吗？", "新套餐")
    assert first != key("好", "要保留吗？")
    assert first != key("好", "要取消")
    assert first != key("好 ", "要取消吗？")
    assert key("好", None) != key("好", "")
    assert key("好", None) != key("好", "None")
    assert key("a|b", "c") != key("a", "b|c")
    assert "要取消" not in repr(first)


def test_selected_history_preserves_referent_and_ignores_message_ids():
    def key(turn, subject, fields):
        history = (
            Message(f"u{turn}", "user", subject),
            Message(f"a{turn}", "assistant", "您确定吗？"),
        )
        return cache_key("intent", fields, snapshot(turn, "就按之前的办", history), {})

    # 即使旧配置未声明 history，也不能遗漏指代变化。
    assert key(2, "取消", INTENT) != key(4, "续费", INTENT)
    full = (*INTENT, "history")
    assert key(2, "取消", full) != key(4, "续费", full)
    assert key(2, "取消", full) == key(4, "取消", full)


def test_keys_separate_agents_dependencies_and_role_specific_state():
    base = snapshot()
    assert cache_key("a", INTENT, base, {}) != cache_key("b", INTENT, base, {})
    assert cache_key("intent", INTENT, base, {}) != cache_key("intent", INTENT[::-1], base, {})
    fields = (*INTENT, "dependencies")
    keep = cache_key("intent", fields, base, {"parent": ANSWER})
    assert keep != cache_key("intent", fields, base, {"parent": Intent(("取消",), False)})
    assert keep != cache_key("intent", fields, base, {"other": ANSWER})
    changed = replace(base, needs={"预算": "100元"}, signals=("简短",))
    assert cache_key("needs", NEEDS, base, {}) != cache_key("needs", NEEDS, changed, {})
    assert cache_key("communication_state", STATE, base, {}) != cache_key(
        "communication_state", STATE, changed, {},
    )


def test_needs_history_distinguishes_sources_and_truncation():
    memory = CallMemory()
    first = snapshot(text="要千兆")
    memory.claim(first)
    message = Message("next", "user", "好")
    busy = memory.snapshot(2, message)
    memory.settle(first, committed=False)
    recovered = memory.snapshot(2, message)
    assert busy.pending == recovered.pending
    key = cache_key("needs", NEEDS, recovered, {})
    assert key != cache_key("needs", NEEDS, busy, {})
    assert key != cache_key("needs", NEEDS, replace(recovered, incomplete=True), {})


def test_invalid_cached_source_is_a_miss_not_a_partial_result():
    cache, events = cache_for()
    current = snapshot()
    key, _ = cache.lookup("needs", current, {}, "1/needs")
    cache.store(key, Needs((Change("预算", "100元", "h1"),)), 1, "1/needs")
    assert cache.lookup("needs", snapshot(2), {}, "2/needs") == (key, None)
    assert len(cache) == 0
    assert [kind for kind, *_ in events.records] == ["cache_miss", "cache_miss"]


def test_expiry_is_inclusive_and_hits_do_not_renew_ttl():
    now = 0
    cache, events = cache_for(ttl=5, clock=lambda: now)
    key, _ = cache.lookup("intent", snapshot(), {}, "1/intent")
    now = 10
    cache.store(key, ANSWER, 1, "1/intent")
    now = 14.99
    assert cache.lookup("intent", snapshot(2), {}, "2/intent") == (None, ANSWER)
    now = 15
    assert cache.lookup("intent", snapshot(3), {}, "3/intent") == (key, None)
    assert len(cache) == 0
    assert [kind for kind, *_ in events.records] == [
        "cache_miss", "cache_hit", "cache_evicted", "cache_miss",
    ]
    assert events.records[2][3]["reason"] == "ttl"


@pytest.mark.parametrize("expired", [False, True])
def test_roles_share_one_limit_and_expired_entries_are_removed_before_lru(expired):
    now = 0
    cache, events = cache_for(limit=2, ttl=5, clock=lambda: now)
    for name, fields, result in [
        ("needs", NEEDS, Needs(())),
        ("intent", INTENT, ANSWER),
        ("communication_state", STATE, CommunicationState(None)),
    ]:
        if name == "communication_state" and expired:
            now = 5
        cache.store(cache_key(name, fields, snapshot(), {}), result, 1, f"1/{name}")
    assert len(cache) == 2
    kind, _, _, detail = events.records.pop()
    assert kind == "cache_evicted"
    assert detail["reason"] == ("ttl" if expired else "lru")
    assert detail["agent"] == ("intent" if expired else "needs")


def test_default_capacity_promotes_hits_and_evicts_the_second_key():
    now = 0
    cache, events = cache_for(clock=lambda: now)

    def put(i):
        key = cache_key("intent", INTENT, snapshot(i, str(i)), {})
        cache.store(key, ANSWER, i, f"{i}/intent")

    for i in range(1, 101):
        put(i)
    now = 1000000
    assert cache.lookup("intent", snapshot(101, "1"), {}, "101/intent")[1] == ANSWER
    put(101)
    assert len(cache) == 100
    assert cache.lookup("intent", snapshot(102, "2"), {}, "102/intent")[1] is None
    assert cache.lookup("intent", snapshot(103, "1"), {}, "103/intent")[1] == ANSWER
    assert cache.lookup("intent", snapshot(104, "101"), {}, "104/intent")[1] == ANSWER
    assert [d["reason"] for kind, _, _, d in events.records if kind == "cache_evicted"] == ["lru"]


def test_late_writes_disabled_roles_and_closed_cache():
    cache, events = cache_for(limit=1)
    assert cache.lookup("disabled", snapshot(), {}, "1/disabled") == (None, None)
    assert not events.records
    key = cache_key("intent", INTENT, snapshot(), {})
    cache.store(key, ANSWER, 2, "2/intent")
    cache.store(key, Intent(("旧判断",), False), 1, "1/intent")
    assert cache.lookup("intent", snapshot(3), {}, "3/intent") == (None, ANSWER)
    cache.close()
    cache.store(key, ANSWER, 4, "4/intent")
    assert len(cache) == 0
    assert cache.lookup("intent", snapshot(5), {}, "5/intent") == (None, None)
    assert len(events.records) == 1


@pytest.mark.parametrize("mode", ["exact", "normalized"])
def test_hit_p95_includes_key_construction_and_validation(mode):
    cache, events = cache_for()

    def sample(turn, index, *, query=False):
        if mode == "exact":
            return snapshot(turn, str(index))
        greeting = "请问您要取消哪一项业务？"
        text = "一项取消，另一项保留。"
        history = (
            Message("subject", "user", f"业务{index}和续费"),
            Message("opening", "assistant", "您好，" + greeting),
        )
        if query:
            history += (Message("prior", "user", text), Message("reply", "assistant", greeting))
        return snapshot(turn, text, history)

    # 在满表中重复读取。计时不包含生成对话快照或后续主模型请求。
    result = Intent((), True)
    for i in range(100):
        key = cache_key("intent", INTENT, sample(i + 1, i), {})
        cache.store(key, result, i + 1, f"{i + 1}/intent")
    assert len(cache) == 100
    for i in range(1000):
        current = sample(101 + i, i % 100, query=True)
        assert cache.lookup("intent", current, {}, f"{current.turn}/intent") == (None, result)
    assert all(d["reason"] == mode for *_, d in events.records)
    samples = sorted(d["lookup_us"] for kind, _, _, d in events.records if kind == "cache_hit")
    assert len(samples) == 1000
    print(f"KV full table {mode}: {len(samples)} hits, p95={samples[949]} us, max={samples[-1]} us")
    assert samples[949] <= 5000


@pytest.mark.parametrize(("left", "right"), [
    ("我要 五百兆 宽带。", "我要500兆宽带！"),
    ("我要取消宽带续费", " 我要取消 宽带续费。"),
    ("一项取消，另一项保留。", "一项取消另一项保留！"),
    ("我想取消一个，另一个保留。", "我想取消一个, 另一个保留"),
])
def test_normalization_uses_one_slot_preserves_model_input_and_does_not_extend_ttl(left, right):
    clock = [0]
    cache, events = cache_for(limit=1, ttl=3, clock=lambda: clock[0])
    key, _ = cache.lookup("intent", snapshot(text=left), {}, "a")
    result = Intent((), True)
    cache.store(key, result, 1, "a")
    clock[0] = 2
    second = snapshot(2, right)
    assert cache.lookup("intent", second, {}, "b") == (None, result)
    assert cache.lookup("intent", snapshot(3, left), {}, "c") == (None, result)
    assert len(cache) == 1
    assert model_input("intent", second, {})["utterance"] == right
    clock[0] = 3
    assert cache.lookup("intent", snapshot(4, right), {}, "d") == (key, None)
    assert [d["reason"] for *_, d in events.records] == ["cold", "normalized", "exact", "ttl", "expired"]
    assert left not in repr(key) + repr(events.records)
    strict = (*INTENT, "history")
    assert cache_key("intent", strict, snapshot(text=left), {}) != cache_key("intent", strict, second, {})


@pytest.mark.parametrize(("left", "right"), [
    ("我要取消宽带续费", "我不要取消宽带续费"),
    ("我要取消宽带续费。", "我要取消宽带续费？"),
    ("我要取消续费", "我要保留续费"),
    ("我要取消宽带", "我要取消宽带续费"),
    ("一项取消，另一项保留", "一项保留，另一项取消"),
    ("我要500兆宽带", "我要5 00兆宽带"),
    ("我要500兆宽带", "我要500元宽带"),
    ("我要500兆宽带", "我要300兆宽带"),
    ("预算上限110.5元", "预算上限1105元"),
    ("预算上限110元", "预算至少110元"),
    ("好", "好！"),
])
def test_sensitive_differences_do_not_hit(left, right):
    assert cache_key("intent", INTENT, snapshot(text=left), {}) != cache_key(
        "intent", INTENT, snapshot(text=right), {},
    )


def test_clarification_preserves_candidates_order_needs_and_changes():
    cache, events = cache_for()
    text = "一项取消，另一项保留。"

    def context(subject, question="请问您要取消哪一项业务？"):
        return snapshot(2, text, (
            Message("u", "user", subject), Message("a", "assistant", question),
        ))

    first = context("维修预约和宽带续费")
    key, _ = cache.lookup("intent", first, {}, "a")
    result = Intent((), True)
    cache.store(key, result, 1, "a")
    alias = context("维修预约和宽带续费", "您具体想取消的是哪项业务呢？")
    assert cache.lookup("intent", alias, {}, "b") == (None, result)
    for other in [
        context("提速申请和宽带续费"), context("宽带续费和维修预约"),
        context("维修预约和宽带续费", "请问您要保留哪一项业务？"),
        context("维修预约和宽带续费", "请问您要取消哪一项"),
        replace(first, needs={"预算": "110元"}),
        replace(first, history=first.history + (
            Message("x", "user", "我改主意了"), Message("y", "assistant", first.history[-1].text),
        )),
    ]:
        assert cache.lookup("intent", other, {}, "c")[1] is None
        assert events.records[-1][3]["reason"] == "context_changed"


def test_normalized_clarification_rejects_concrete_result_and_keeps_exact_match():
    cache, events = cache_for()
    first = snapshot(text="一项取消，另一项保留。")
    key, _ = cache.lookup("intent", first, {}, "a")
    cache.store(key, ANSWER, 1, "a")
    alternate = snapshot(2, "一项取消另一项保留")
    retry, result = cache.lookup("intent", alternate, {}, "b")
    assert retry is not None and result is None
    assert events.records[-1][3]["reason"] == "rejected"
    assert cache.lookup("intent", first, {}, "c") == (None, ANSWER)
    cache.store(retry, ANSWER, 2, "b")
    assert len(cache) == 1
    assert cache.lookup("intent", alternate, {}, "d") == (None, ANSWER)
    assert cache.lookup("intent", first, {}, "e")[1] is None


def test_unresolved_references_and_pending_needs_skip_reads_and_writes():
    cache, events = cache_for()
    memory = CallMemory()
    memory.claim(snapshot(text="先取消续费"))
    pending = memory.snapshot(2, Message("new", "user", "好"))
    for current in [pending, replace(snapshot(), incomplete=True), snapshot(text="就按之前的办")]:
        assert cache.lookup("intent", current, {}, "a") == (None, None)
    assert [kind for kind, *_ in events.records] == ["cache_bypassed"] * 3
    assert [d["reason"] for *_, d in events.records] == ["incomplete", "incomplete", "reference"]
    assert len(cache) == 0
