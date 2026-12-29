import pytest

from voice_agent.domain.conversation.memory import (
    CallMemory, Change, CommunicationState, Intent, Message, Needs,
)


def turn(memory, number, text):
    snapshot = memory.snapshot(number, Message(f"m{number}", "user", text))
    memory.claim(snapshot)
    return snapshot


@pytest.mark.parametrize("latest", ["100元", "200元", None])
def test_older_result_can_supplement_but_cannot_undo_reaffirmation_change_or_removal(latest):
    memory = CallMemory()
    first = turn(memory, 2, "预算100元")
    memory.commit(first, Needs((Change("预算", "100元"),)))
    late = turn(memory, 3, "改150元，要千兆")
    newest = turn(memory, 4, "再改预算")
    memory.commit(newest, Needs((Change("预算", latest),)))
    memory.commit(late, Needs((Change("预算", "150元"), Change("带宽", "千兆"))))
    result = memory.snapshot(5)
    expected = {"带宽": "千兆"}
    if latest:
        expected["预算"] = latest
    assert result.needs == expected
    assert result.version == 3
    assert newest.needs == {"预算": "100元"}
    assert newest.pending[0].message.text == "改150元，要千兆"
    with pytest.raises(TypeError):
        newest.needs["预算"] = "无法改写"


def test_no_judgment_does_not_clear_signals_and_explicit_clear_has_a_version():
    memory = CallMemory()
    memory.commit(memory.snapshot(2), CommunicationState(("简短",)))
    memory.commit(memory.snapshot(3), CommunicationState(None))
    assert memory.snapshot(4).signals == ("简短",)
    memory.commit(memory.snapshot(5), CommunicationState(()))
    memory.commit(memory.snapshot(4), CommunicationState(("赶时间",)))
    memory.commit(memory.snapshot(6), Intent(("改预算",), False))
    assert memory.snapshot(7).signals == ()
    assert memory.snapshot(7).version == 2


def test_empty_result_only_settles_claimed_sources_and_snapshot_does_not_change():
    memory = CallMemory()
    third = turn(memory, 3, "预算150元")
    fourth = turn(memory, 4, "就按刚才的")
    assert set(fourth.sources) == {"current"}
    memory.commit(fourth, Needs(()))
    fifth = turn(memory, 5, "还有别的吗")
    assert [e.message.id for e in fifth.pending] == ["m3"]
    memory.commit(third, Needs((Change("预算", "150元"),)))
    assert not fifth.needs
    assert memory.snapshot(6).needs == {"预算": "150元"}


def test_recovered_change_uses_original_turn_even_when_newer_request_succeeded_first():
    memory = CallMemory()
    third = turn(memory, 3, "预算150元，需要千兆")
    fourth = turn(memory, 4, "撤销预算")
    memory.commit(fourth, Needs((Change("预算", None),)))
    memory.settle(third, committed=False)
    fifth = turn(memory, 5, "确认")
    assert fifth.sources["h1"].turn == 3
    memory.commit(fifth, Needs((Change("预算", "150元", "h1"), Change("带宽", "千兆", "h1"))))
    sixth = turn(memory, 6, "好")
    assert sixth.needs == {"带宽": "千兆"}
    assert not sixth.pending


@pytest.mark.parametrize("invalid", [Change("预算", None), Change("其他", None, "fake")])
def test_invalid_batch_is_atomic(invalid):
    memory = CallMemory()
    snapshot = turn(memory, 1, "预算150元")
    with pytest.raises(ValueError):
        memory.commit(snapshot, Needs((Change("预算", "150元"), invalid)))
    assert memory.snapshot(2).version == 0


def test_limit_keeps_latest_pending_and_marks_incomplete_history():
    memory = CallMemory()
    for number in range(1, 5):
        snapshot = turn(memory, number, "确认")
        memory.settle(snapshot, committed=False)
    current = Message("m5", "user", "确认")
    question = Message("q", "assistant", "预算是多少")
    fifth = memory.snapshot(5, current, (question, current), pending_limit=2)
    assert fifth.incomplete
    assert [item.turn for item in fifth.pending] == [3, 4]
    assert fifth.history == (question,)


def test_failed_backlog_is_bounded_and_recovers_without_restoring_revoked_fields():
    memory = CallMemory()
    for number in range(1, 201):
        snapshot = turn(memory, number, "旧预算" if number < 200 else "撤销预算")
        memory.settle(snapshot, committed=False)
    backlog = memory.snapshot(201, Message("check", "user", "核对"), pending_limit=1000)
    assert backlog.incomplete
    assert [item.turn for item in backlog.pending] == list(range(169, 201))
    # 201 轮认领当前原话时也占一个名额，淘汰最早的 169 轮。
    for number, size in enumerate((8, 8, 8, 7), start=201):
        snapshot = turn(memory, number, "确认")
        assert snapshot.incomplete and len(snapshot.pending) == size
        change = Change("预算", None, "h8") if number == 201 else Change("预算", "100元", "h1")
        memory.commit(snapshot, Needs((change,)))
    recovered = turn(memory, 205, "确认")
    assert not recovered.pending and not recovered.incomplete and not recovered.needs


def test_overflow_releases_evicted_claims_and_keeps_inflight_snapshot_immutable():
    memory = CallMemory()
    first = turn(memory, 1, "要千兆")
    for number in range(2, 101):
        turn(memory, number, "确认")
    assert len(memory._claimed) == len(memory._pending) == memory.MAX_PENDING
    assert first.sources["current"].message.text == "要千兆"
    memory.settle(first, committed=False)
    latest = memory.snapshot(101, Message("last", "user", "继续"))
    assert latest.incomplete and set(latest.sources) == {"current"}
    assert [item.turn for item in latest.pending] == list(range(93, 101))


def test_delayed_claim_only_recovers_pending_sources_and_old_settlement_cannot_release_them():
    memory = CallMemory()
    first = turn(memory, 1, "要千兆")
    second = turn(memory, 2, "预算100元")
    base = memory.snapshot(3, Message("m3", "user", "预算150元"))
    memory.settle(first, committed=False)
    memory.commit(second, Needs((Change("预算", "100元"),)))
    claimed = memory.claim(base, recover=True)
    assert set(base.sources) == {"current"}
    assert not claimed.needs and claimed.version == base.version
    assert [e.turn for e in claimed.sources.values()] == [1, 3]
    memory.settle(first, committed=False)
    fourth = memory.snapshot(4, Message("m4", "user", "好"))
    assert set(fourth.sources) == {"current"}
    memory.commit(claimed, Needs((Change("带宽", "千兆", "h1"), Change("预算", "150元", "current"))))
    final = memory.snapshot(5, Message("m5", "user", "好"))
    assert not final.pending and final.needs == {"预算": "150元", "带宽": "千兆"}
