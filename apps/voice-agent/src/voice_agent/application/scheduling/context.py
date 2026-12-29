"""从固定的轮次快照选取输入。关联 ID、轮号、版本和调用来源留在应用内。"""

from collections.abc import Hashable, Mapping
from dataclasses import dataclass, field

from voice_agent.domain.conversation.intent_cache import IntentContext, intent_context
from voice_agent.domain.conversation.memory import (
    Analysis, CommunicationState, Intent, Message, Snapshot,
)


def analysis_data(result: Analysis) -> dict:
    if isinstance(result, Intent):
        return {
            "intents": list(result.intents),
            "needs_clarification": result.needs_clarification,
        }
    if isinstance(result, CommunicationState):
        return {"signals": None if result.signals is None else list(result.signals)}
    changes = []
    for change in result.changes:
        item = {"field": change.field, "op": "remove" if change.value is None else "set"}
        if change.value is not None:
            item["value"] = change.value
        # source_ref 只在本次需求分析请求内有意义。
        changes.append(item)
    return {"changes": changes}


def _recent(history: tuple[Message, ...], turns: int) -> tuple[Message, ...]:
    for index in range(len(history) - 1, -1, -1):
        if history[index].role == "user":
            turns -= 1
            if turns == 0:
                return history[index:]
    return history


def _needs_history(snapshot: Snapshot) -> list[Message]:
    """保留待核对原话、紧邻它的提问和本轮提问。窗口外的原话按时间补在前面。"""
    history = snapshot.history
    visible = {item.id for item in history}
    pending = {item.message.id: item.message for item in snapshot.pending}
    selected = [msg for key, msg in pending.items() if key not in visible]
    for i, item in enumerate(history):
        if item.id in pending or (
            item.role == "assistant" and (i == len(history) - 1 or history[i + 1].id in pending)
        ):
            selected.append(item)
    return selected


def model_input(
    name: str, snapshot: Snapshot, dependencies: Mapping[str, Analysis]
) -> dict:
    if snapshot.current is None:
        raise ValueError("missing user utterance")
    data = {"utterance": snapshot.current.text}
    refs = {}
    if name == "needs":
        data["known_needs"] = dict(snapshot.needs)
        history = _needs_history(snapshot)
        if len(snapshot.sources) > 1:
            refs = {item.message.id: ref for ref, item in snapshot.sources.items()}
            data["source_ref"] = "current"
        if snapshot.incomplete:
            data["history_incomplete"] = True
    elif name == "intent":
        history = _recent(snapshot.history, 1)
    elif name == "communication_state":
        history = _recent(snapshot.history, 2)
        data["previous_signals"] = list(snapshot.signals)
    else:
        raise ValueError("unregistered analyzer")

    data["history"] = [
        {"role": msg.role, "text": msg.text, **({"source_ref": refs[msg.id]} if msg.id in refs else {})}
        for msg in history
    ]
    if dependencies:
        data["dependencies"] = {key: analysis_data(value) for key, value in dependencies.items()}
    return data


@dataclass(frozen=True, slots=True)
class CacheKey:
    agent: str
    fields: tuple[tuple[str, Hashable], ...] = field(repr=False)
    intent: IntentContext | None = field(default=None, repr=False)


def cache_key(
    name: str, fields: tuple[str, ...], snapshot: Snapshot, dependencies: Mapping[str, Analysis],
) -> CacheKey:
    """意图始终保护相关业务背景。消息 ID、轮号和模型用量不参与匹配。"""
    intent = None
    if name == "intent":
        intent = intent_context(snapshot, _recent(snapshot.history, 1), strict="history" in fields)

    def value(key: str) -> Hashable:
        if key == "utterance":
            if intent:
                return intent.utterance
            return snapshot.current.text if snapshot.current is not None else None
        if key == "last_assistant_message":
            if intent and intent.pending_action:
                return ("clarify_operation", intent.pending_action)
            if intent and intent.history and intent.history[-1][0] == "assistant":
                return intent.history[-1][1]
            return next((m.text for m in reversed(snapshot.history) if m.role == "assistant"), None)
        if key == "history":
            # 用模型实际收到的历史构造键。补提引用只在这组原话中有意义。
            data = model_input(name, snapshot, {})
            messages = tuple(
                (item["role"], item["text"], item.get("source_ref")) for item in data["history"]
            )
            return messages, data.get("source_ref"), data.get("history_incomplete", False)
        if key == "known_needs":
            return tuple(sorted(snapshot.needs.items()))
        if key == "previous_signals":
            return snapshot.signals
        if key == "dependencies":
            return tuple(dependencies.items())
        raise ValueError(f"agents.{name}.cache.key_fields: unsupported field {key}")

    return CacheKey(name, tuple((key, value(key)) for key in fields), intent)


def main_state(snapshot: Snapshot, visible: set[str]) -> dict:
    """主模型已有会话历史，仅补入移出窗口的待核对原话。"""
    state = {}
    if snapshot.needs:
        state["known_needs"] = dict(snapshot.needs)
    if snapshot.signals:
        state["previous_signals"] = list(snapshot.signals)
    missing = [e.message.text for e in snapshot.pending if e.message.id not in visible]
    if missing:
        state["earlier_utterances"] = missing
    if snapshot.incomplete:
        state["history_incomplete"] = True
    return state
