"""通话内同步记录调度状态。只保留数值和分类，不读取异步通知队列。"""

from collections import Counter, defaultdict
from dataclasses import dataclass
from math import ceil
from statistics import median

from voice_agent.application.scheduling.execution import Execution, TaskState
from voice_agent.domain.scheduling.batch import BatchDecision, TargetState


def _rate(count: int, total: int) -> float | None:
    return count / total if total else None


def _latency(samples: list[float]) -> dict:
    if not samples:
        return {"count": 0, "p50": None, "p95": None}
    ordered = sorted(samples)
    return {
        "count": len(ordered),
        "p50": round(median(ordered), 3),
        "p95": round(ordered[ceil(len(ordered) * 0.95) - 1], 3),
    }


@dataclass(slots=True)
class TokenUsage:
    """每次模型请求只占一个位置。流式用量更新覆盖此前的累计值。"""

    input_tokens: int | None = None
    output_tokens: int | None = None


def _usage(samples: list[TokenUsage]) -> dict:
    result = {"requests": len(samples)}
    for field in ("input_tokens", "output_tokens"):
        values = [getattr(sample, field) for sample in samples]
        known = [value for value in values if type(value) is int and value >= 0]
        missing = len(samples) - len(known)
        subtotal = sum(known)
        result[field] = subtotal if not missing else None
        result[f"known_{field}"] = subtotal
        result[f"missing_{field}"] = missing
    return result


class ScheduleMetrics:
    def __init__(self) -> None:
        self.submitted = 0
        self._waits: list[float] = []
        self._timeouts = 0
        self._fallbacks: Counter[str] = Counter()
        self._outcomes: Counter[TaskState] = Counter()
        self._cancelled: Counter[str] = Counter()
        self._rejected: Counter[str] = Counter()
        self._queue_cancelled = 0
        self._waiting_cancelled = 0
        self._durations: dict[str, list[float]] = defaultdict(list)
        self._main: list[TokenUsage] = []
        self._sub: list[TokenUsage] = []
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_reasons: Counter[str] = Counter()
        self.cache_bypassed = 0
        self.direct_answers = 0
        self.saved_sub_requests = 0
        self.evictions: Counter[str] = Counter()

    def main_request(self) -> TokenUsage:
        usage = TokenUsage()
        self._main.append(usage)
        return usage

    def sub_request(self) -> TokenUsage:
        usage = TokenUsage()
        self._sub.append(usage)
        return usage

    def settle(self, decision: BatchDecision, elapsed_ms: float) -> None:
        self._waits.append(elapsed_ms)
        if any(t.state == TargetState.TIMEOUT for t in decision.targets):
            self._timeouts += 1
        if decision.fallback_reason is not None:
            self._fallbacks[decision.fallback_reason.value] += 1

    def finish(self, job: Execution) -> None:
        """每个节点只交付一次终态，排队撤销和前置未就绪不计入执行取消。"""
        if job.state == TaskState.REJECTED:
            self._rejected[job.reason or "unknown"] += 1
        if job.started_at is None:
            if job.state == TaskState.CANCELLED:
                if job.entered_queue:
                    self._queue_cancelled += 1
                else:
                    self._waiting_cancelled += 1
            return
        self._outcomes[job.state] += 1
        if job.state == TaskState.CANCELLED:
            self._cancelled[job.reason or "unknown"] += 1
        if job.ended_at is not None:
            self._durations[job.name].append((job.ended_at - job.started_at) * 1000)

    def finalize(self, call_id: str, turns: int, peak: int, dropped: int) -> dict:
        """关闭时仅调用一次，汇总后释放随通话长度增长的样本。"""
        batches = len(self._waits)
        executions = self._outcomes.total()
        cancelled = self._cancelled.total()
        fallbacks = self._fallbacks.total()
        summary = {
            "call_id": call_id, "turns": turns, "dropped_events": dropped,
            "batches": batches, "unsettled_batches": self.submitted - batches,
            "wait_ms": _latency(self._waits),
            "timeout_batches": self._timeouts, "timeout_rate": _rate(self._timeouts, batches),
            "fallback_batches": fallbacks, "fallback_rate": _rate(fallbacks, batches),
            "fallback_reasons": dict(self._fallbacks),
            "executions": executions, "peak_concurrency": peak,
            "execution_ms": {name: _latency(values) for name, values in self._durations.items()},
            "succeeded": self._outcomes[TaskState.SUCCEEDED],
            "failed": self._outcomes[TaskState.FAILED],
            "execution_timeouts": self._outcomes[TaskState.TIMED_OUT],
            "cancelled": cancelled, "cancel_rate": _rate(cancelled, executions),
            "cancel_reasons": dict(self._cancelled),
            "queue_cancelled": self._queue_cancelled, "waiting_cancelled": self._waiting_cancelled,
            "rejected": self._rejected.total(), "reject_reasons": dict(self._rejected),
            "cache_hits": self.cache_hits, "cache_misses": self.cache_misses,
            "cache_hit_exact": self.cache_reasons["exact"],
            "cache_hit_normalized": self.cache_reasons["normalized"],
            "cache_miss_cold": self.cache_reasons["cold"],
            "cache_miss_context_changed": self.cache_reasons["context_changed"],
            "cache_miss_expired": self.cache_reasons["expired"],
            "cache_rejected": self.cache_reasons["rejected"],
            "cache_bypassed": self.cache_bypassed,
            "direct_answers": self.direct_answers,
            "saved_sub_requests": self.saved_sub_requests,
            "cache_hit_rate": _rate(self.cache_hits, self.cache_hits + self.cache_misses),
            "cache_expired": self.evictions["ttl"], "cache_lru_evicted": self.evictions["lru"],
            "main": _usage(self._main), "sub": _usage(self._sub),
        }
        self._waits.clear()
        self._durations.clear()
        self._main.clear()
        self._sub.clear()
        return summary
