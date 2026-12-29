"""按需目标的批次判定。不依赖时钟、执行器或主模型。"""

from dataclasses import dataclass, replace
from enum import StrEnum


class TargetState(StrEnum):
    PENDING = "pending"
    SUCCESS = "success"
    UNAVAILABLE = "unavailable"
    REJECTED = "rejected"
    TIMEOUT = "timeout"


class FallbackReason(StrEnum):
    REQUIRED_REJECTED = "required_rejected"
    ALL_TIMEOUT = "all_timeout"
    REQUIRED_TIMEOUT = "required_timeout"


@dataclass(frozen=True, slots=True)
class Target:
    name: str
    required: bool
    state: TargetState


@dataclass(frozen=True, slots=True)
class BatchDecision:
    targets: tuple[Target, ...]
    fallback_reason: FallbackReason | None

    @property
    def fallback_agents(self) -> tuple[str, ...]:
        """只选择触发此次降级的角色，保留工具请求顺序。"""
        if self.fallback_reason is None:
            return ()
        if self.fallback_reason == FallbackReason.ALL_TIMEOUT:
            return tuple(t.name for t in self.targets)
        state = (
            TargetState.REJECTED
            if self.fallback_reason == FallbackReason.REQUIRED_REJECTED
            else TargetState.TIMEOUT
        )
        return tuple(t.name for t in self.targets if t.required and t.state == state)


def settle(targets: tuple[Target, ...], *, expired: bool) -> BatchDecision | None:
    """调用方提供有序、去重的有效目标。仍须等待时返回 None。"""
    if not targets:
        return None
    rejected = any(t.required and t.state == TargetState.REJECTED for t in targets)
    if not rejected and not expired and any(t.state == TargetState.PENDING for t in targets):
        return None

    # 关键项被拒时立即结算，其他尚在等待的项目不计超时。
    pending = TargetState.UNAVAILABLE if rejected else TargetState.TIMEOUT
    final = tuple(
        replace(t, state=pending) if t.state == TargetState.PENDING else t for t in targets
    )
    reason = None
    if rejected:
        reason = FallbackReason.REQUIRED_REJECTED
    elif all(t.state == TargetState.TIMEOUT for t in final):
        reason = FallbackReason.ALL_TIMEOUT
    elif any(t.required and t.state == TargetState.TIMEOUT for t in final):
        reason = FallbackReason.REQUIRED_TIMEOUT
    return BatchDecision(final, reason)
