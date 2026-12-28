from pathlib import Path

import pytest
import yaml

from voice_agent.bootstrap.scheduling import Capability, load_schedule, parse_schedule
from voice_agent.domain.scheduling.plan import EventKind, Plan, Rule, Trigger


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
    assert not config.plan.periods
    with pytest.raises(TypeError):
        config.plan.rules["extra"] = Rule("extra")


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
