"""通话内只读输入与按客户发言先后合并的状态。"""

from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Literal, Mapping


@dataclass(frozen=True, slots=True)
class Message:
    id: str
    role: Literal["user", "assistant"]
    text: str


@dataclass(frozen=True, slots=True)
class Evidence:
    turn: int
    message: Message


@dataclass(frozen=True, slots=True)
class Snapshot:
    turn: int
    version: int
    current: Message | None
    history: tuple[Message, ...]
    needs: Mapping[str, str]
    signals: tuple[str, ...]
    pending: tuple[Evidence, ...]
    sources: Mapping[str, Evidence]
    incomplete: bool = False


@dataclass(frozen=True, slots=True)
class Intent:
    intents: tuple[str, ...]
    needs_clarification: bool


@dataclass(frozen=True, slots=True)
class Change:
    field: str
    value: str | None  # None 表示撤销
    source_ref: str | None = None

    def source(self, snapshot: Snapshot) -> Evidence:
        ref = self.source_ref
        if ref is None and len(snapshot.sources) == 1:
            ref = "current"
        if ref not in snapshot.sources:
            raise ValueError("invalid source_ref")
        return snapshot.sources[ref]


@dataclass(frozen=True, slots=True)
class Needs:
    changes: tuple[Change, ...]

    def validate(self, snapshot: Snapshot) -> None:
        seen = set()
        for change in self.changes:
            if not change.field.strip() or change.field in seen:
                raise ValueError("empty or duplicate field")
            if change.value is not None and not change.value.strip():
                raise ValueError("empty value")
            change.source(snapshot)
            seen.add(change.field)


@dataclass(frozen=True, slots=True)
class CommunicationState:
    signals: tuple[str, ...] | None


Analysis = Intent | Needs | CommunicationState


class CallMemory:
    """仅由单个通话的事件循环更新，不持有整份会话历史。"""

    MAX_PENDING = 32

    def __init__(self) -> None:
        self._version = 0
        self._fields: dict[str, tuple[int, str | None]] = {}
        self._signals: tuple[str, ...] = ()
        self._signals_turn = -1
        self._pending: dict[str, Evidence] = {}
        self._claimed: dict[str, int] = {}
        self._truncated = False

    def snapshot(
        self,
        turn: int,
        current: Message | None = None,
        history: tuple[Message, ...] = (),
        *,
        pending_limit: int = 8,
    ) -> Snapshot:
        needs = {
            name: value for name, (_, value) in self._fields.items() if value is not None
        }
        pending: tuple[Evidence, ...] = ()
        sources = {}
        incomplete = False
        if current is not None:
            # 在途原话可供参考。只有失败或打断后释放的原话可由新任务补提。
            # 按需任务可能晚于下一轮才认领，以原话轮次而非插入顺序选取。
            recent = sorted(self._pending.values(), key=lambda item: item.turn, reverse=True)
            pending = tuple(reversed(recent[:pending_limit]))
            incomplete = self._truncated or len(pending) < len(self._pending)
            for item in pending:
                if item.message.id not in self._claimed:
                    sources[f"h{len(sources) + 1}"] = item
            sources["current"] = Evidence(turn, current)
            history = tuple(m for m in history if m.id != current.id)
        return Snapshot(
            turn, self._version, current, history, MappingProxyType(needs), self._signals,
            pending, MappingProxyType(sources), incomplete,
        )

    def claim(self, snapshot: Snapshot, *, recover: bool = False) -> Snapshot:
        """按需任务可能在快照生成后才接手旧任务。只补入快照内刚释放的来源。"""
        if recover and snapshot.current is not None:
            sources = {}
            for item in snapshot.pending:
                key = item.message.id
                if key in self._pending and key not in self._claimed:
                    sources[f"h{len(sources) + 1}"] = item
            sources["current"] = snapshot.sources["current"]
            if sources != snapshot.sources:
                snapshot = replace(snapshot, sources=MappingProxyType(sources))
        for item in snapshot.sources.values():
            key = item.message.id
            self._pending.setdefault(key, item)
            self._claimed[key] = snapshot.turn
        while len(self._pending) > self.MAX_PENDING:
            oldest = min(self._pending, key=lambda key: self._pending[key].turn)
            del self._pending[oldest]
            self._claimed.pop(oldest, None)
            self._truncated = True
        return snapshot

    def settle(self, snapshot: Snapshot, *, committed: bool) -> None:
        for item in snapshot.sources.values():
            key = item.message.id
            if self._claimed.get(key) == snapshot.turn:
                del self._claimed[key]
                if committed:
                    del self._pending[key]
        if committed and not self._pending:
            self._truncated = False

    def commit(self, snapshot: Snapshot, result: Analysis) -> None:
        """校验整批来源再合并，撤销记录也保存轮次。"""
        updated = False
        if isinstance(result, Needs):
            result.validate(snapshot)
            for change in result.changes:
                turn = change.source(snapshot).turn
                previous = self._fields.get(change.field)
                if previous is None or turn > previous[0]:
                    self._fields[change.field] = turn, change.value
                    updated = True
            self.settle(snapshot, committed=True)
        elif isinstance(result, CommunicationState) and result.signals is not None:
            if snapshot.turn > self._signals_turn:
                self._signals = result.signals
                self._signals_turn = snapshot.turn
                updated = True
        if updated:
            self._version += 1
