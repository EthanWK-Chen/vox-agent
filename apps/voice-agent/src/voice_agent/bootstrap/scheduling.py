"""将本地 YAML 转成只读调度计划。密钥沿用供应商环境配置。"""

from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

import yaml

from voice_agent.domain.scheduling.plan import (
    CachePolicy, EventKind, ExecutionPolicy, Plan, Rule, SchedulePolicy, Trigger,
)


@dataclass(frozen=True, slots=True)
class Capability:
    scope: str
    events: frozenset[EventKind] = frozenset({EventKind.USER_TURN, EventKind.ROUND})
    can_prefetch: bool = False
    required_cache_fields: frozenset[str] = frozenset()
    optional_cache_fields: frozenset[str] = frozenset()


# 三种通用分析均需要非空的客户定稿。其他生命周期事件可绑定支持无发言输入的能力。
CAPABILITIES = MappingProxyType({
    "intent": Capability(
        "turn", can_prefetch=True,
        required_cache_fields=frozenset({"utterance", "last_assistant_message"}),
        optional_cache_fields=frozenset({"history"}),
    ),
    "needs": Capability(
        "call", required_cache_fields=frozenset({"utterance", "history", "known_needs"}),
    ),
    "communication_state": Capability(
        "call", can_prefetch=True,
        required_cache_fields=frozenset({"utterance", "history", "previous_signals"}),
    ),
})


@dataclass(frozen=True, slots=True)
class ModelConfig:
    provider: str
    model: str
    temperature: float | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True, slots=True)
class ScheduleConfig:
    plan: Plan
    models: Mapping[str, ModelConfig]


class _Loader(yaml.SafeLoader):
    """拒绝静默覆盖键值，同名节点必须在配置阶段报错。"""

    def construct_mapping(self, node, deep=False):
        seen = set()
        for key, _ in node.value:
            if key.tag != "tag:yaml.org,2002:str" or not key.value.strip():
                raise ValueError(f"line {key.start_mark.line + 1}: expected nonempty string key")
            if key.value in seen:
                raise ValueError(f"line {key.start_mark.line + 1}: duplicate key {key.value}")
            seen.add(key.value)
        return super().construct_mapping(node, deep)


def _mapping(value: object, path: str, fields: set[str] | None = None) -> dict:
    if not isinstance(value, dict):
        raise ValueError(f"{path}: expected mapping")
    if fields is not None:
        for name in value:
            if name not in fields:
                raise ValueError(f"{path}.{name}: unknown field")
    return value


def _text(value: object, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{path}: expected nonempty text")
    return value.strip()


def _flag(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{path}: expected boolean")
    return value


def _positive(value: object, path: str) -> int:
    if type(value) is not int or value <= 0:
        raise ValueError(f"{path}: expected positive integer")
    return value


def _trigger(item: object, path: str) -> Trigger:
    data = _mapping(item, path)
    try:
        event = EventKind(data.get("event"))
    except ValueError as exc:
        raise ValueError(f"{path}.event: unknown call event") from exc
    interval = {EventKind.ROUND: "every_turns", EventKind.TIMER: "interval_seconds"}.get(event)
    _mapping(data, path, {"event", interval} if interval else {"event"})
    return Trigger(event, _positive(data.get(interval), f"{path}.{interval}") if interval else 0)


def _model(alias: str, entry: object) -> ModelConfig:
    path = f"models.{alias}"
    model = _mapping(entry, path, {"provider", "model"})
    provider = _text(model.get("provider"), f"{path}.provider")
    if provider not in ("dashscope", "volcengine", "openai"):
        raise ValueError(f"{path}.provider: unsupported provider")
    return ModelConfig(provider, _text(model.get("model"), f"{path}.model"))


def _inference(base: ModelConfig, entry: object, path: str) -> ModelConfig:
    data = _mapping(entry, path, {"temperature", "max_output_tokens"})
    temperature = data.get("temperature")
    if "temperature" in data:
        if type(temperature) not in (int, float) or not 0 <= temperature <= 2:
            raise ValueError(f"{path}.temperature: expected number in [0, 2]")
    limit = None
    if "max_output_tokens" in data:
        limit = _positive(data["max_output_tokens"], f"{path}.max_output_tokens")
    return ModelConfig(base.provider, base.model, temperature, limit)


def _policy(data: dict) -> SchedulePolicy:
    timeout = _mapping(data.get("timeout", {}), "timeout", {"wait_timeout_ms", "execution_timeout_ms"})
    concurrency = _mapping(data.get("concurrency", {}), "concurrency", {"max_concurrent_tasks"})
    cache = _mapping(data.get("cache", {}), "cache", {"max_entries"})
    fallback = _mapping(data.get("fallback", {}), "fallback", {"backup_prompt"})
    return SchedulePolicy(**timeout, **concurrency, **cache, **fallback)


def _cache(entry: object, path: str, capability: Capability, has_parents: bool) -> CachePolicy:
    data = _mapping(entry, path, {"enabled", "key_fields", "ttl_seconds"})
    enabled = _flag(data.get("enabled", False), f"{path}.enabled")
    ttl = data.get("ttl_seconds", 0)
    if type(ttl) is not int or ttl < 0:
        raise ValueError(f"{path}.ttl_seconds: expected nonnegative integer")
    fields = data.get("key_fields", [])
    if not isinstance(fields, list):
        raise ValueError(f"{path}.key_fields: expected list")
    keys = tuple(_text(key, f"{path}.key_fields[{i}]") for i, key in enumerate(fields))
    allowed = capability.required_cache_fields | capability.optional_cache_fields
    if enabled and not allowed:
        raise ValueError(f"{path}.enabled: unsupported for this agent")
    if has_parents:
        allowed = allowed | {"dependencies"}
    if len(set(keys)) != len(keys):
        raise ValueError(f"{path}.key_fields: duplicate field")
    for index, key in enumerate(keys):
        if key not in allowed:
            raise ValueError(f"{path}.key_fields[{index}]: unsupported field {key}")
    if enabled:
        if not keys:
            raise ValueError(f"{path}.key_fields: expected nonempty list")
        missing = capability.required_cache_fields.difference(keys)
        if missing:
            raise ValueError(f"{path}.key_fields: missing {', '.join(sorted(missing))}")
    return CachePolicy(enabled, keys, ttl)


_NODE_FIELDS = {
    "model", "enabled", "inference", "result_scope", "triggers", "on_demand", "depends_on", "prefetch",
    "required", "execution_policy", "max_concurrency", "max_queue_size", "execution_timeout_ms",
    "backup_prompt", "cache",
}


def parse_schedule(
    text: str, capabilities: Mapping[str, Capability] = CAPABILITIES
) -> ScheduleConfig | None:
    """代码注册能力与支持的输入，配置不能动态导入代码。"""
    try:
        root = yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as exc:
        mark = getattr(exc, "problem_mark", None)
        suffix = f" at line {mark.line + 1}" if mark else ""
        raise ValueError(f"Invalid scheduling YAML{suffix}") from None
    data = _mapping(root, "schedule", {
        "enabled", "models", "agents", "timeout", "concurrency", "fallback", "cache",
    })
    if not _flag(data.get("enabled"), "enabled"):
        return None
    policy = _policy(data)
    models = {
        alias: _model(alias, entry)
        for alias, entry in _mapping(data.get("models"), "models").items()
    }
    rules = {}
    selected = {}
    for name, entry in _mapping(data.get("agents"), "agents").items():
        path = f"agents.{name}"
        node = _mapping(entry, path, _NODE_FIELDS)
        if name not in capabilities:
            raise ValueError(f"{path}: unregistered agent")
        if not _flag(node.get("enabled", True), f"{path}.enabled"):
            continue
        capability = capabilities[name]
        if node.get("result_scope") != capability.scope:
            raise ValueError(f"{path}.result_scope: expected {capability.scope}")
        alias = _text(node.get("model"), f"{path}.model")
        if alias not in models:
            raise ValueError(f"{path}.model: unknown model alias")
        selected[name] = _inference(models[alias], node.get("inference", {}), f"{path}.inference")
        triggers = node.get("triggers", [])
        parents = node.get("depends_on", [])
        if not isinstance(triggers, list):
            raise ValueError(f"{path}.triggers: expected list")
        if not isinstance(parents, list):
            raise ValueError(f"{path}.depends_on: expected list")
        bindings = tuple(_trigger(t, f"{path}.triggers[{i}]") for i, t in enumerate(triggers))
        for index, binding in enumerate(bindings):
            if binding.kind not in capability.events:
                raise ValueError(f"{path}.triggers[{index}].event: unsupported {binding.kind}")
        prefetch = _flag(node.get("prefetch", False), f"{path}.prefetch")
        if prefetch and not capability.can_prefetch:
            raise ValueError(f"{path}.prefetch: unsupported for this agent")
        try:
            execution = ExecutionPolicy(node.get("execution_policy", "parallel"))
        except ValueError as exc:
            raise ValueError(f"{path}.execution_policy: expected parallel, latest or serial") from exc
        rules[name] = Rule(
            name=name,
            prefetch=prefetch,
            triggers=bindings,
            on_demand=_flag(node.get("on_demand", False), f"{path}.on_demand"),
            depends_on=tuple(_text(p, f"{path}.depends_on") for p in parents),
            result_scope=capability.scope,
            required=_flag(node.get("required", False), f"{path}.required"),
            execution_policy=execution,
            max_queue_size=(
                _positive(node["max_queue_size"], f"{path}.max_queue_size")
                if "max_queue_size" in node else None
            ),
            max_concurrency=(
                _positive(node["max_concurrency"], f"{path}.max_concurrency")
                if "max_concurrency" in node else None
            ),
            execution_timeout_ms=(
                _positive(node["execution_timeout_ms"], f"{path}.execution_timeout_ms")
                if "execution_timeout_ms" in node else None
            ),
            backup_prompt=(
                _text(node["backup_prompt"], f"{path}.backup_prompt")
                if "backup_prompt" in node else None
            ),
            cache=_cache(node.get("cache", {}), f"{path}.cache", capability, bool(parents)),
        )
    return ScheduleConfig(Plan(rules, policy), MappingProxyType(selected))


def load_schedule(
    path: str | None, capabilities: Mapping[str, Capability] = CAPABILITIES
) -> ScheduleConfig | None:
    if not path or not path.strip():
        return None
    file = Path(path.strip()).expanduser()
    if not file.is_absolute():
        file = Path(__file__).resolve().parents[3] / file
    return parse_schedule(file.read_text(encoding="utf-8-sig"), capabilities)
