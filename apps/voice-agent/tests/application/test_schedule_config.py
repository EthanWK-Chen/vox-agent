from pathlib import Path

import pytest
import yaml

from voice_agent.bootstrap.scheduling import Capability, load_schedule, parse_schedule
from voice_agent.domain.scheduling.plan import EventKind, ExecutionPolicy, Plan, Rule, Trigger


EXAMPLE = Path(__file__).resolve().parents[2] / "scheduling.example.yaml"


def test_example_resolves_per_node_options_and_relative_path(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    config = load_schedule(EXAMPLE.name)
    assert config.plan.tools == ("intent", "communication_state")
    assert config.plan.select(EventKind.USER_TURN) == ("needs",)
    assert not config.plan.select(EventKind.ROUND, turn=2)
    assert config.plan.select(EventKind.ROUND, turn=3) == ("communication_state",)
    assert config.models["intent"].max_output_tokens == 64
    assert config.models["intent"].temperature == 0.0
    assert config.models["communication_state"].max_output_tokens == 80
    assert not any(r.prefetch for r in config.plan.rules.values())
    assert config.models["needs"].max_output_tokens == 256
    assert config.models["needs"].temperature == 0.1
    intent = config.plan.rules["intent"]
    assert intent.required and intent.result_scope == "turn"
    assert intent.execution_policy is ExecutionPolicy.PARALLEL
    assert intent.max_concurrency == 2 and intent.backup_prompt
    assert intent.cache.enabled and intent.cache.ttl_seconds == 0
    assert intent.cache.key_fields == ("utterance", "last_assistant_message")
    for name in ("communication_state", "needs"):
        rule = config.plan.rules[name]
        assert rule.result_scope == "call" and not rule.required
        assert rule.execution_policy is ExecutionPolicy.LATEST
        assert not rule.cache.enabled
    assert not config.plan.periods
    with pytest.raises(TypeError):
        config.plan.rules["extra"] = Rule("extra")


def test_legacy_plan_keeps_independent_tasks_and_supplies_default_policy():
    plan = parse_schedule("""
enabled: true
models: {light: {provider: dashscope, model: qwen-flash}}
agents:
  intent: {model: light, result_scope: turn, on_demand: true}
  needs: {model: light, result_scope: call, triggers: [{event: user_turn}]}
""").plan
    assert plan.tools == ("intent",)
    assert plan.select(EventKind.USER_TURN) == ("needs",)
    assert plan.rules["needs"].result_scope == "call"
    assert plan.policy.wait_timeout_ms == 500
    assert plan.policy.execution_timeout_ms == 3000
    assert plan.policy.max_concurrent_tasks == 10
    assert plan.policy.max_entries == 100
    assert plan.policy.backup_prompt.strip()
    for rule in plan.rules.values():
        assert not rule.required and not rule.cache.enabled
        assert rule.execution_policy is ExecutionPolicy.PARALLEL
        assert rule.max_concurrency is None and rule.backup_prompt is None
        assert plan.execution_timeout_ms(rule.name) == 3000


@pytest.mark.parametrize("wait_ms", [300, 500])
def test_custom_policy_and_node_overrides_are_independent(wait_ms):
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["timeout"] = {"wait_timeout_ms": wait_ms, "execution_timeout_ms": 4200}
    data["concurrency"]["max_concurrent_tasks"] = 4
    data["cache"]["max_entries"] = 12
    data["fallback"]["backup_prompt"] = "请澄清。"
    data["agents"]["needs"].update(
        execution_policy="serial", execution_timeout_ms=15000, max_queue_size=3,
    )
    data["agents"]["intent"]["cache"] = {
        "enabled": True, "ttl_seconds": 60,
        "key_fields": ["history", "last_assistant_message", "utterance"],
    }
    plan = parse_schedule(yaml.safe_dump(data)).plan
    assert plan.policy.wait_timeout_ms == wait_ms
    assert plan.policy.max_concurrent_tasks == 4 and plan.policy.max_entries == 12
    assert plan.policy.backup_prompt == "请澄清。"
    assert plan.execution_timeout_ms("needs") == 15000
    assert plan.execution_timeout_ms("intent") == 4200
    assert plan.rules["needs"].execution_policy is ExecutionPolicy.SERIAL
    assert plan.rules["needs"].max_queue_size == 3
    cache = plan.rules["intent"].cache
    assert cache.ttl_seconds == 60
    assert cache.key_fields == ("history", "last_assistant_message", "utterance")


@pytest.mark.parametrize(("path", "value"), [
    ("timeout", []),
    ("timeout.wait_timeout_ms", 299),
    ("timeout.wait_timeout_ms", 501),
    ("timeout.wait_timeout_ms", 400.0),
    ("timeout.wait_timeout_ms", True),
    ("timeout.execution_timeout_ms", 0),
    ("timeout.execution_timeout_ms", True),
    ("timeout.unknown", 1),
    ("concurrency.max_concurrent_tasks", -1),
    ("concurrency.max_concurrent_tasks", True),
    ("cache.max_entries", 0),
    ("cache.max_entries", False),
    ("fallback.backup_prompt", "  "),
    ("fallback.backup_prompt", 1),
    ("agents.intent.required", 1),
    ("agents.intent.execution_policy", "priority"),
    ("agents.intent.execution_timeout_ms", None),
    ("agents.intent.execution_timeout_ms", False),
    ("agents.intent.max_concurrency", 0),
    ("agents.intent.max_concurrency", True),
    ("agents.intent.max_queue_size", 1),
    ("agents.needs.max_queue_size", 0),
    ("agents.needs.max_queue_size", True),
    ("agents.intent.backup_prompt", " "),
    ("agents.intent.cache.enabled", "false"),
    ("agents.intent.cache.ttl_seconds", -1),
    ("agents.intent.cache.ttl_seconds", True),
    ("agents.intent.cache.key_fields", []),
    ("agents.intent.cache.key_fields", "utterance"),
    ("agents.intent.cache.key_fields", ["utterance"]),
    ("agents.intent.cache.key_fields", ["utterance", "last_assistant_message", "utterance"]),
    ("agents.intent.cache.key_fields", ["utterance", "last_assistant_message", "known_needs"]),
    ("agents.intent.cache.key_fields", ["utterance", "last_assistant_message", 1]),
    ("agents.intent.cache.typo", 42),
])
def test_invalid_policy_reports_field_path(path, value):
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    node = data
    *parents, key = path.split(".")
    for parent in parents:
        node = node[parent]
    node[key] = value
    with pytest.raises(ValueError) as exc:
        parse_schedule(yaml.safe_dump(data))
    assert path in str(exc.value)


@pytest.mark.parametrize(("name", "state"), [
    ("needs", "known_needs"),
    ("communication_state", "previous_signals"),
])
def test_call_scope_cache_requires_role_inputs(name, state):
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    keys = ["utterance", "history"]
    data["agents"][name]["cache"] = {"enabled": True, "key_fields": keys}
    with pytest.raises(ValueError, match=f"agents.{name}.cache.key_fields: missing {state}"):
        parse_schedule(yaml.safe_dump(data))
    keys.append(state)
    rule = parse_schedule(yaml.safe_dump(data)).plan.rules[name]
    assert rule.cache.key_fields == tuple(keys) and rule.cache.ttl_seconds == 0


def test_cache_key_must_cover_dependencies_when_present():
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    intent = data["agents"]["intent"]
    intent["depends_on"] = ["needs"]
    with pytest.raises(ValueError, match="agents.intent.cache.key_fields: missing dependencies"):
        parse_schedule(yaml.safe_dump(data))
    intent["cache"]["key_fields"].append("dependencies")
    plan = parse_schedule(yaml.safe_dump(data)).plan
    assert plan.rules["intent"].cache.key_fields[-1] == "dependencies"


def test_model_and_agent_overrides_are_local():
    data = yaml.safe_load(EXAMPLE.read_text(encoding="utf-8"))
    data["models"]["other"] = {"provider": "openai", "model": "test-model"}
    data["agents"]["needs"]["model"] = "other"
    data["agents"]["intent"]["enabled"] = False
    data["agents"]["communication_state"]["depends_on"] = ["needs"]
    config = parse_schedule(yaml.safe_dump(data))
    assert config.models["needs"].model == "test-model"
    assert config.models["communication_state"].model == "qwen-flash"
    assert config.plan.tools == ("communication_state",)
    assert config.plan.rules["communication_state"].depends_on == ("needs",)


def test_absent_or_disabled_plan_leaves_pipeline_untouched():
    assert load_schedule(None) is None
    assert parse_schedule("enabled: false") is None


def test_non_turn_events_require_a_capability_that_accepts_them():
    supported = frozenset({EventKind.CONNECTED, EventKind.TIMER, EventKind.HANGUP})
    config = parse_schedule("""
enabled: true
models: {light: {provider: dashscope, model: qwen-flash}}
agents:
  observer:
    model: light
    result_scope: call
    triggers:
      - {event: connected}
      - {event: timer, interval_seconds: 5}
      - {event: hangup}
""", {"observer": Capability("call", supported)})
    assert config.plan.periods == (5,)
    for kind in supported:
        assert config.plan.select(kind, period=5) == ("observer",)


@pytest.mark.parametrize(("fragment", "replacement", "error"), [
    ("enabled: true", "enabled: true\nenabled: false", "duplicate key"),
    ("enabled: true", "enabled: 'true'", "enabled"),
    ("provider: dashscope", "provider: unknown", "models.light.provider"),
    ("model: light", "model: missing", "agents.intent.model"),
    ("intent:", "typo:", "agents.typo"),
    ("result_scope: turn", "result_scope: call", "agents.intent.result_scope"),
    ("on_demand: true", "typo: true", "agents.intent.typo"),
    ("temperature: 0.0", "temperature: .nan", "agents.intent.inference.temperature"),
    ("max_output_tokens: 64", "max_output_tokens: true", "max_output_tokens"),
    ("prefetch: false", "prefetch: 'true'", "agents.intent.prefetch"),
    ("prefetch: false", "prefetch: true\n    depends_on: [needs]", "agents.intent.prefetch"),
    ("needs:\n", "needs:\n    prefetch: true\n", "agents.needs.prefetch"),
    ("event: user_turn", "event: agent_started", "agents.needs.triggers[0].event"),
    ("event: user_turn", "event: connected", "unsupported connected"),
    ("every_turns: 3", "every_turns: 0", "agents.communication_state.triggers[0].every_turns"),
    ("every_turns: 3", "every_turns: 1.5", "every_turns"),
    ("every_turns: 3", "interval_seconds: 1", "interval_seconds"),
    ("depends_on: []", "depends_on: [intent]", "intent unavailable"),
    ("depends_on: []", "depends_on: [nothing]", "missing or disabled nothing"),
    ("depends_on: []", "depends_on: [communication_state]", "cycle"),
    ("depends_on: []", "depends_on: [needs, needs]", "duplicate dependency"),
])
def test_invalid_config_is_rejected_before_dispatch(fragment, replacement, error):
    text = EXAMPLE.read_text(encoding="utf-8").replace(fragment, replacement, 1)
    with pytest.raises(ValueError) as exc:
        parse_schedule(text)
    assert error in str(exc.value)


def test_prefetch_is_opt_in_for_independent_tools():
    text = EXAMPLE.read_text(encoding="utf-8").replace("prefetch: false", "prefetch: true")
    config = parse_schedule(text)
    assert {r.name for r in config.plan.rules.values() if r.prefetch} == {"intent", "communication_state"}
    with pytest.raises(ValueError, match="agents.intent.prefetch"):
        parse_schedule(text.replace("on_demand: true", "on_demand: false", 1))


def test_disabled_dependency_and_indirect_cycle_are_rejected():
    text = EXAMPLE.read_text(encoding="utf-8").replace("depends_on: []", "depends_on: [needs]")
    with pytest.raises(ValueError, match="disabled needs"):
        parse_schedule(text.replace("needs:\n", "needs:\n    enabled: false\n"))
    with pytest.raises(ValueError, match="cycle: .* -> .* ->"):
        parse_schedule(text.replace("needs:\n", "needs:\n    depends_on: [communication_state]\n"))


def test_periodic_dependencies_must_be_present_on_every_matching_event():
    def build(kind, first, second):
        return Plan({
            "b": Rule("b", (Trigger(kind, second),), depends_on=("a",)),
            "a": Rule("a", (Trigger(kind, first),)),
        })

    assert build(EventKind.ROUND, 2, 4).select(EventKind.ROUND, turn=4) == ("b", "a")
    with pytest.raises(ValueError, match="unavailable"):
        build(EventKind.ROUND, 3, 4)
    with pytest.raises(ValueError, match="unavailable"):
        build(EventKind.TIMER, 2, 4)
    assert build(EventKind.TIMER, 2, 2).periods == (2,)
