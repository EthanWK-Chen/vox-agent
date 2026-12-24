"""从固定的轮次快照选取输入。关联 ID、轮号、版本和调用来源留在应用内。"""

from collections.abc import Mapping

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
