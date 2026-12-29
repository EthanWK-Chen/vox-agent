"""固定话术三组对照。只供离线测试和显式启用的联调脚本使用。"""

import asyncio
from collections import defaultdict
from dataclasses import replace
from math import ceil
from statistics import median

from voice_agent.application.scheduling.call import CallScheduler
from voice_agent.application.scheduling.events import RuntimeEvents
from voice_agent.application.scheduling.tool_batch import BatchResult
from voice_agent.domain.scheduling.batch import BatchDecision, Target, TargetState
from voice_agent.domain.scheduling.plan import CachePolicy, ExecutionPolicy


def variants(plan):
    """只在评测副本上切换策略，不改模型、触发、依赖和提前分析设置。"""
    uncached = replace(plan, rules={
        name: replace(rule, cache=CachePolicy()) for name, rule in plan.rules.items()
    })
    baseline = replace(
        uncached,
        policy=replace(plan.policy, execution_timeout_ms=60000,
                       max_concurrent_tasks=max(1, len(plan.rules))),
        rules={
            name: replace(rule, required=False, execution_policy=ExecutionPolicy.PARALLEL,
                          max_concurrency=None, max_queue_size=None, execution_timeout_ms=None)
            for name, rule in uncached.rules.items()
        },
    )
    return [("A", baseline), ("B", uncached), ("C", plan)]


async def wait_for_all(run, plan, names, started, clock, wait):
    """复现 #9 的整批等待。外层模拟电话另有 60 秒保护时限。"""
    for name in names:
        run.submit(name)
    results = await asyncio.gather(*(run.wait(name) for name in names))
    by_name = dict(zip(names, results, strict=True))
    targets = tuple(
        Target(name, False, TargetState.SUCCESS if value is not None else TargetState.UNAVAILABLE)
        for name, value in by_name.items()
    )
    batch = BatchResult(f"batch/{run.snapshot.turn}", 0, (clock() - started) * 1000,
                        BatchDecision(targets, None))
    return batch, by_name


class ProbeScheduler(CallScheduler):
    """保留当前轮的公开批次结论，直答和无效请求均不产生批次。"""

    def begin(self, *args, **kwargs):
        self.current = super().begin(*args, **kwargs)
        return self.current


class ProbeEvents(RuntimeEvents):
    """按来源轮同步记录查表与任务终态，避免关机或慢订阅者丢失样本。"""

    def __init__(self, group, rows):
        super().__init__(group)
        self.rows = rows

    def publish(self, kind, turn, task_id, **details):
        if not 1 <= turn <= len(self.rows):
            return
        row = self.rows[turn - 1]
        if kind in ("cache_hit", "cache_miss"):
            row["lookups"].append({
                "agent": details["agent"], "hit": kind == "cache_hit", "us": details["lookup_us"],
                "reason": details["reason"],
            })
        elif kind == "cache_bypassed":
            row.setdefault("bypassed", []).append(details["reason"])
        elif kind in ("agent_cancelled", "agent_rejected", "agent_execution_timeout"):
            row["stops"].append([details["agent"], kind, details.get("reason")])


def record_batch(row, batch):
    if batch is None:
        row.update(path="direct" if len(row["main"]) == 1 else "invalid", used=[])
        return
    decision = batch.decision
    states = {item.name: item.state.value for item in decision.targets}
    path = "normal" if all(value == "success" for value in states.values()) else "partial"
    reason = decision.fallback_reason
    row.update(
        path="fallback" if reason else path, used=list(states), states=states,
        fallback=reason.value if reason else None, wait_ms=round(batch.elapsed_ms, 3),
    )
    if TargetState.TIMEOUT in states.values():
        row["overrun_ms"] = round(batch.elapsed_ms - batch.limit_ms, 3)


def _distribution(samples):
    if not samples:
        return None
    values = sorted(samples)
    return {"n": len(values), "p50": round(median(values), 3),
            "p95": values[ceil(0.95 * len(values)) - 1]}


def _usage(requests):
    totals = {"calls": len(requests)}
    for i, field in enumerate(("input_tokens", "output_tokens")):
        values = [request.get("tokens", [None, None])[i] for request in requests]
        totals[field] = sum(values) if None not in values else None
        totals["known_" + field] = sum(v for v in values if v is not None)
        totals["missing_" + field] = values.count(None)
    return totals


def statistics_for(rows):
    batches = [row for row in rows if row["used"]]
    timeouts = [row["overrun_ms"] for row in batches if "overrun_ms" in row]
    fallbacks = sum(row["path"] == "fallback" for row in batches)
    lookups = [item for row in rows for item in row["lookups"]]
    hits = [item["us"] for item in lookups if item["hit"]]
    report = {
        "rounds": len(rows), "matched": sum(row["match"] for row in rows),
        "batches": len(batches), "timeouts": len(timeouts), "fallbacks": fallbacks,
        "timeout_rate": len(timeouts) / len(batches) if batches else None,
        "fallback_rate": fallbacks / len(batches) if batches else None,
        "cache_hits": len(hits), "cache_lookups": len(lookups),
        "cache_bypassed": sum(len(row.get("bypassed", ())) for row in rows),
        "cache_hit_exact": sum(item["reason"] == "exact" for item in lookups),
        "cache_hit_normalized": sum(item["reason"] == "normalized" for item in lookups),
        "cache_hit_rate": len(hits) / len(lookups) if lookups else None,
        "hit_us": _distribution(hits),
    }
    for field in ("text_ms", "audio_ms", "decision_ms", "wait_ms", "resume_ms", "overrun_ms"):
        report[field] = _distribution([row[field] for row in rows if field in row])
    for role in ("main", "sub"):
        report[role] = _usage([request for row in rows for request in row[role]])
    return report


def _pair_key(row):
    return row["trial"], row["case"], row["utterance"], tuple(sorted(row["used"]))


def paired_comparison(rows, mode):
    base = [row for row in rows if row["mode"] == "A"]
    current = [row for row in rows if row["mode"] == mode]
    index = {_pair_key(row): row for row in base if row["path"] != "invalid"}
    pairs = [(index[_pair_key(row)], row) for row in current
             if row["path"] != "invalid" and _pair_key(row) in index]
    by_path = defaultdict(list)
    for a, b in pairs:
        if "audio_ms" in a and "audio_ms" in b:
            by_path[b["path"]].append((a["audio_ms"], b["audio_ms"]))
    direct = by_path.get("direct", [])
    a50 = median(a for a, _ in direct) if direct else None
    b50 = median(b for _, b in direct) if direct else None
    return {
        "paired": len(pairs), "unpaired_A": len(base) - len(pairs),
        "unpaired_variant": len(current) - len(pairs),
        "paired_direct_audio": len(direct), "baseline_p50_ms": a50, "variant_p50_ms": b50,
        "direct_regression": round(b50 / a50 - 1, 6) if a50 else None,
        "within_5_percent": b50 <= a50 * 1.05 if a50 else None,
        "paired_audio_ms": {
            path: {"A": _distribution([a for a, _ in values]),
                   mode: _distribution([b for _, b in values])}
            for path, values in by_path.items()
        },
    }


def comparison_report(rows):
    groups = defaultdict(list)
    for row in rows:
        groups[row["mode"], "all"].append(row)
        groups[row["mode"], row["path"]].append(row)
    return {
        "groups": {f"{mode}/{path}": statistics_for(cohort)
                   for (mode, path), cohort in groups.items()},
        "vs_A": {mode: paired_comparison(rows, mode) for mode in ("B", "C")},
    }
