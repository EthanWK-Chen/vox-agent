"""每通电话独占一张有界的分析结果表。所有读写均在同一事件循环中完成。"""

from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from time import perf_counter_ns

from voice_agent.application.ports.analysis import Result
from voice_agent.application.scheduling.context import CacheKey, cache_key
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.metrics import ScheduleMetrics
from voice_agent.domain.conversation.intent_cache import IntentContext, bypass_reason
from voice_agent.domain.conversation.memory import Analysis, Snapshot
from voice_agent.domain.scheduling.plan import Plan


@dataclass(frozen=True, slots=True)
class _Entry:
    analysis: Analysis = field(repr=False)
    turn: int
    expires_at: float | None
    intent: IntentContext | None = field(repr=False)

    def expired(self, now: float) -> bool:
        return self.expires_at is not None and now >= self.expires_at

    def match(self, key: CacheKey, snapshot: Snapshot) -> str:
        Result(self.analysis).validate(key.agent, snapshot)
        if self.intent is None:
            return "exact"
        assert key.intent is not None
        return self.intent.match(key.intent, self.analysis)


class AnalysisCache:
    def __init__(
        self, plan: Plan, events: RuntimeEvents, clock: Callable[[], float],
        *, metrics: ScheduleMetrics | None = None,
    ) -> None:
        self._plan = plan
        self._metrics = metrics or ScheduleMetrics()
        self._events = events
        self._clock = clock
        self._entries: OrderedDict[CacheKey, _Entry] = OrderedDict()
        self._closed = False

    def __len__(self) -> int:
        return len(self._entries)

    def close(self) -> None:
        self._closed = True
        self._entries.clear()

    def _evict(self, key: CacheKey, reason: str, turn: int, task_id: str) -> None:
        del self._entries[key]
        self._metrics.evictions[reason] += 1
        self._events.publish("cache_evicted", turn, task_id, agent=key.agent, reason=reason)

    def lookup(
        self, name: str, snapshot: Snapshot, dependencies: Mapping[str, Analysis], task_id: str,
    ) -> tuple[CacheKey | None, Analysis | None]:
        """仅未命中时交回待写入的键，命中不重写或续期。"""
        policy = self._plan.rules[name].cache
        if self._closed or not policy.enabled:
            return None, None
        start = perf_counter_ns()
        if name == "intent" and (reason := bypass_reason(snapshot)):
            self._metrics.cache_bypassed += 1
            self._events.publish("cache_bypassed", snapshot.turn, task_id, agent=name, reason=reason)
            return None, None
        key = cache_key(name, policy.key_fields, snapshot, dependencies)
        entry = self._entries.get(key)
        now = self._clock()
        if entry is None:
            # 仅在未命中时区分冷键和已有同句的其他业务背景，不影响匹配与 LRU。
            changed = key.intent is not None and any(
                other.intent is not None and other.intent.utterance == key.intent.utterance
                and not saved.expired(now) for other, saved in self._entries.items()
            )
            reason = "context_changed" if changed else "cold"
        elif entry.expired(now):
            self._evict(key, "ttl", snapshot.turn, task_id)
            reason = "expired"
            entry = None
        else:
            try:
                reason = entry.match(key, snapshot)
            except ValueError:
                # 不能把旧来源引用直接用于新一轮。
                del self._entries[key]
                reason = "rejected"
            if reason == "rejected":
                entry = None
        self._metrics.cache_reasons[reason] += 1
        if entry is not None:
            self._entries.move_to_end(key)
            self._metrics.cache_hits += 1
        else:
            self._metrics.cache_misses += 1
        elapsed = (perf_counter_ns() - start) // 1000
        self._events.publish(
            "cache_hit" if entry is not None else "cache_miss",
            snapshot.turn, task_id, agent=name, lookup_us=elapsed, reason=reason,
        )
        if entry is not None:
            return None, entry.analysis
        return key, None

    def store(self, key: CacheKey, analysis: Analysis, turn: int, task_id: str) -> None:
        """只接收已校验、已采用且来源轮已正常播完的结果。"""
        if self._closed:
            return
        now = self._clock()
        for other, entry in tuple(self._entries.items()):
            if entry.expired(now):
                self._evict(other, "ttl", turn, task_id)
        current = self._entries.get(key)
        if current is not None:
            if current.turn >= turn:
                return
            self._entries.move_to_end(key)
        elif len(self._entries) >= self._plan.policy.max_entries:
            self._evict(next(iter(self._entries)), "lru", turn, task_id)
        ttl = self._plan.rules[key.agent].cache.ttl_seconds
        self._entries[key] = _Entry(analysis, turn, now + ttl if ttl else None, key.intent)
