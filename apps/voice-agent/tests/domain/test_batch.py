"""等待上限和执行时限分开，模型调用的先后不改变降级判定。"""

from dataclasses import FrozenInstanceError

import pytest

from voice_agent.domain.scheduling.batch import FallbackReason, Target, TargetState, settle


@pytest.mark.parametrize(("required", "other", "expired", "reason", "agents"), [
    ("success", "success", False, None, ()),
    ("success", "pending", True, None, ()),
    ("success", "rejected", False, None, ()),
    ("pending", "success", True, FallbackReason.REQUIRED_TIMEOUT, ("intent",)),
    ("pending", "pending", True, FallbackReason.ALL_TIMEOUT, ("state", "intent")),
    ("rejected", "pending", False, FallbackReason.REQUIRED_REJECTED, ("intent",)),
    ("rejected", "success", False, FallbackReason.REQUIRED_REJECTED, ("intent",)),
    ("unavailable", "pending", True, None, ()),
    ("unavailable", "unavailable", False, None, ()),
])
def test_decision_preserves_order_and_only_marks_affected_roles(
    required, other, expired, reason, agents,
):
    targets = (
        Target("state", False, TargetState(other)),
        Target("intent", True, TargetState(required)),
    )
    decision = settle(targets, expired=expired)
    assert decision.fallback_reason == reason
    assert decision.fallback_agents == agents
    assert [t.name for t in decision.targets] == ["state", "intent"]
    assert all(t.state != TargetState.PENDING for t in decision.targets)
    if required == "rejected" and other == "pending":
        assert decision.targets[0].state == TargetState.UNAVAILABLE
    if required == "success" and other == "pending":
        assert decision.targets[0].state == TargetState.TIMEOUT
    with pytest.raises(FrozenInstanceError):
        decision.targets[0].state = TargetState.SUCCESS


@pytest.mark.parametrize("state", [TargetState.SUCCESS, TargetState.UNAVAILABLE, TargetState.REJECTED])
def test_noncritical_outcomes_do_not_settle_while_another_target_can_still_finish(state):
    targets = (Target("one", False, state), Target("two", False, TargetState.PENDING))
    assert settle(targets, expired=False) is None


def test_empty_batch_never_falls_back_and_single_optional_timeout_does():
    assert settle((), expired=True) is None
    decision = settle((Target("state", False, TargetState.PENDING),), expired=True)
    assert decision.fallback_reason == FallbackReason.ALL_TIMEOUT
    assert decision.fallback_agents == ("state",)
