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


@dataclass(frozen=True, slots=True)
class Plan:
    rules: Mapping[str, Rule]

    def __post_init__(self) -> None:
        rules = dict(self.rules)
        graph = TopologicalSorter()
        for name, rule in rules.items():
            path = f"agents.{name}"
            if not name or rule.name != name:
                raise ValueError(f"{path}: invalid agent name")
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
        object.__setattr__(self, "rules", MappingProxyType(rules))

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
