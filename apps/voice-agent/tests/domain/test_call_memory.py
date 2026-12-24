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
