"""校验通话调度计划。在执行前拒绝不可满足的依赖。"""

from dataclasses import dataclass
from enum import StrEnum
from graphlib import CycleError, TopologicalSorter
from types import MappingProxyType
from typing import Mapping


class EventKind(StrEnum):
    CONNECTED = "connected"
    USER_TURN = "user_turn"
    ROUND = "round"
    TIMER = "timer"
    HANGUP = "hangup"


class ExecutionPolicy(StrEnum):
    PARALLEL = "parallel"
    LATEST = "latest"
    SERIAL = "serial"


@dataclass(frozen=True, slots=True)
class SchedulePolicy:
    """可跨进程传递的全局策略，不含任何通话运行状态。"""

    wait_timeout_ms: int = 500
    execution_timeout_ms: int = 3000
    max_concurrent_tasks: int = 10
    max_entries: int = 100
    backup_prompt: str = (
        "根据客户当前发言和已确认的上下文继续对话。\n"
        "信息不足时主动澄清，不得编造事实。\n"
        "不向客户透露内部分析或超时情况。"
    )

    def __post_init__(self) -> None:
        if type(self.wait_timeout_ms) is not int or not 300 <= self.wait_timeout_ms <= 500:
            raise ValueError("timeout.wait_timeout_ms: expected integer in [300, 500]")
        for path, value in (
            ("timeout.execution_timeout_ms", self.execution_timeout_ms),
            ("concurrency.max_concurrent_tasks", self.max_concurrent_tasks),
            ("cache.max_entries", self.max_entries),
        ):
            if type(value) is not int or value <= 0:
                raise ValueError(f"{path}: expected positive integer")
        if not isinstance(self.backup_prompt, str) or not self.backup_prompt.strip():
            raise ValueError("fallback.backup_prompt: expected nonempty text")


@dataclass(frozen=True, slots=True)
class CachePolicy:
    enabled: bool = False
    key_fields: tuple[str, ...] = ()
    ttl_seconds: int = 0


@dataclass(frozen=True, slots=True)
class Trigger:
    kind: EventKind
    interval: int = 0

    def __post_init__(self) -> None:
        periodic = self.kind in (EventKind.ROUND, EventKind.TIMER)
        if type(self.interval) is not int or (self.interval < 1 if periodic else self.interval != 0):
            raise ValueError(f"Invalid interval for {self.kind}")

    def covers(self, child: "Trigger") -> bool:
        """父任务必须在子任务每次自动触发时都能取得相同的事件输入。"""
        if child.kind == EventKind.ROUND:
            return self.kind == EventKind.USER_TURN or (
                self.kind == EventKind.ROUND and child.interval % self.interval == 0
            )
        return self == child


@dataclass(frozen=True, slots=True)
class Rule:
    name: str
    triggers: tuple[Trigger, ...] = ()
    on_demand: bool = False
    depends_on: tuple[str, ...] = ()
    prefetch: bool = False
    result_scope: str = "turn"
    required: bool = False
    execution_policy: ExecutionPolicy = ExecutionPolicy.PARALLEL
    max_concurrency: int | None = None
    max_queue_size: int | None = None
    execution_timeout_ms: int | None = None
    backup_prompt: str | None = None
    cache: CachePolicy = CachePolicy()


@dataclass(frozen=True, slots=True)
class Plan:
    rules: Mapping[str, Rule]
    policy: SchedulePolicy = SchedulePolicy()

    def __post_init__(self) -> None:
        rules = dict(self.rules)
        graph = TopologicalSorter()
        for name, rule in rules.items():
            path = f"agents.{name}"
            if not name or rule.name != name:
                raise ValueError(f"{path}: invalid agent name")
            if rule.max_queue_size is not None:
                if rule.execution_policy != ExecutionPolicy.SERIAL:
                    raise ValueError(f"{path}.max_queue_size: only supported for serial")
                if type(rule.max_queue_size) is not int or rule.max_queue_size <= 0:
                    raise ValueError(f"{path}.max_queue_size: expected positive integer")
            if rule.prefetch and (not rule.on_demand or rule.depends_on):
                raise ValueError(f"{path}.prefetch: requires on_demand without dependencies")
            if len(set(rule.depends_on)) != len(rule.depends_on):
                raise ValueError(f"{path}.depends_on: duplicate dependency")
            if len(set(rule.triggers)) != len(rule.triggers):
                raise ValueError(f"{path}.triggers: duplicate trigger")
            for parent in rule.depends_on:
                if parent not in rules:
                    raise ValueError(f"{path}.depends_on: missing or disabled {parent}")
            graph.add(name, *rule.depends_on)
        try:
            graph.prepare()
        except CycleError as exc:
            raise ValueError("agents dependency cycle: " + " -> ".join(exc.args[1])) from exc

        for name, rule in rules.items():
            for parent in rule.depends_on:
                inputs = rules[parent].triggers
                for event in rule.triggers:
                    if not any(t.covers(event) for t in inputs):
                        raise ValueError(
                            f"agents.{name}.depends_on: {parent} unavailable for {event.kind}"
                        )
            if rule.cache.enabled and rule.depends_on and "dependencies" not in rule.cache.key_fields:
                raise ValueError(f"agents.{name}.cache.key_fields: missing dependencies")
        object.__setattr__(self, "rules", MappingProxyType(rules))

    def execution_timeout_ms(self, name: str) -> int:
        return self.rules[name].execution_timeout_ms or self.policy.execution_timeout_ms

    @property
    def tools(self) -> tuple[str, ...]:
        return tuple(name for name, rule in self.rules.items() if rule.on_demand)

    @property
    def periods(self) -> tuple[int, ...]:
        return tuple(sorted({
            t.interval for r in self.rules.values()
            for t in r.triggers if t.kind == EventKind.TIMER
        }))

    def select(
        self, kind: EventKind, *, turn: int = 0, period: int = 0
    ) -> tuple[str, ...]:
        def matches(t: Trigger) -> bool:
            if t.kind != kind:
                return False
            if kind == EventKind.ROUND:
                return turn > 0 and turn % t.interval == 0
            if kind == EventKind.TIMER:
                return t.interval == period
            return True

        return tuple(
            name for name, rule in self.rules.items() if any(map(matches, rule.triggers))
        )
