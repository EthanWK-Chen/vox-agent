"""意图复用边界。只比较快照中的证据，不推断客户选择，也不改写模型输入。"""

import re
from dataclasses import dataclass, field
from typing import Literal

from voice_agent.domain.conversation.memory import Analysis, Intent, Message, Snapshot


# 只认完整句式。未知表达默认保留所有可见历史和原文。
_ACTION = r"取消|保留|撤回|暂停|办理|开通|恢复"
_OBJECT = r"宽带(?:自动续费|续费|提速)?|自动续费|续费|维修预约|提速申请"
_OPERATION = re.compile(rf"(?:我想|我要|请帮我|帮我)?({_ACTION})({_OBJECT})")
_SPEED = re.compile(r"(?:我要|我想要|我需要|需要)?(一百|二百|两百|三百|五百|一千|[0-9]+)兆宽带")
_MB = {"一百": "100", "二百": "200", "两百": "200", "三百": "300", "五百": "500", "一千": "1000"}
_CHOICE = re.compile(
    r"((?:我要|我想|请帮我|帮我)?(?:(?:一项|一个)(?:取消|保留)|(?:取消|保留)(?:一项|一个)))"
    r"[ \t]*[，,]?[ \t]*((?:另一项|另一个)(?:取消|保留))"
)
_REFERENCE = re.compile(r"之前的|原来那个|上次的|就那个|就这个|按之前|照旧|刚才那个")
_QUESTION = re.compile(r"(?:请问)?您(?:具体)?(?:要|想)(取消|保留)(?:的是)?哪一?项业务呢?[？?]")
_SPACES = re.compile(r"(?<=[一-鿿0-9])[ \t]+(?=[一-鿿0-9])")
History = tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True, repr=False)
class IntentContext:
    scope: Literal["independent", "clarification", "strict"]
    utterance: str
    history: History
    needs: tuple[tuple[str, str], ...]
    # 精确与标准化匹配共用一个容量位置。原始输入只用于判断命中类型。
    original: tuple[str, History] = field(compare=False)
    pending_action: str | None = None

    def match(self, other: "IntentContext", analysis: Analysis) -> str:
        """在同一标准化键内检查结果能否交给本轮。"""
        if self.original == other.original:
            return "exact"
        if self.scope == "clarification" and analysis != Intent((), True):
            return "rejected"
        return "normalized"


def bypass_reason(snapshot: Snapshot) -> str | None:
    if snapshot.incomplete or snapshot.pending or snapshot.current is None:
        return "incomplete"
    if _REFERENCE.search(snapshot.current.text):
        return "reference"
    return None


def _statement(text: str) -> str:
    # 后续必须整句匹配，不能把数字间的空格、逗号或小数点随意去掉。
    text = text.strip()
    if re.search(r"[0-9]\s+[0-9]", text):
        return text
    return _SPACES.sub("", text).rstrip("。！!")


def _choice(text: str) -> str | None:
    match = _CHOICE.fullmatch(_statement(text))
    if match and ("取消" in match[1]) != ("取消" in match[2]):
        return "".join(match.groups())
    return None


def _question(text: str) -> str:
    return re.sub(r"^您好[，,]\s*(?=请问)", "", text.strip(), count=1)


def _pending_action(message: tuple[str, str]) -> str | None:
    role, text = message
    if role == "assistant" and (match := _QUESTION.fullmatch(_question(text))):
        return match[1]
    return None


def intent_context(snapshot: Snapshot, recent: tuple[Message, ...], *, strict: bool) -> IntentContext:
    assert snapshot.current is not None
    raw = snapshot.current.text
    needs = tuple(sorted(snapshot.needs.items()))
    text = _statement(raw)
    speed = _SPEED.fullmatch(text)
    if not strict and (_OPERATION.fullmatch(text) or speed):
        if speed:
            text = text[:speed.start(1)] + _MB.get(speed[1], speed[1]) + "兆宽带"
        original = tuple((m.role, m.text) for m in recent)
        history = tuple((role, _question(s) if role == "assistant" else s) for role, s in original)
        return IntentContext("independent", text, history, needs, (raw, original))

    history = tuple((m.role, m.text) for m in snapshot.history)
    choice = _choice(raw)
    if not strict and choice:
        action = _pending_action(history[-1]) if history else None
        context = history
        if action:
            # 仅移除同一个问题下的重复回答。更早的候选业务和改口按原顺序保留。
            end = len(history) - 1
            while end >= 2 and history[end - 1][0] == "user":
                if _choice(history[end - 1][1]) != choice or _pending_action(history[end - 2]) != action:
                    break
                end -= 2
            context = history[:end]
        return IntentContext("clarification", choice, context, needs, (raw, history), action)

    return IntentContext("strict", raw, history, needs, (raw, history))
