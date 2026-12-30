"""本地演示订单。每次查询独立校验本轮单号，播报仅取自受限状态表。"""

from enum import Enum, auto
import re

from voice_agent.domain.conversation.memory import Message


class OrderStatus(Enum):
    SHIPPED = auto()
    PACKING = auto()
    NOT_FOUND = auto()
    UNAVAILABLE = auto()


LOOKUP = "lookup_order"
CLARIFY = "请逐位说出要查的四位演示订单号，请勿提供真实订单或验证码。"
NOT_QUERIED = "尚未查询演示订单，您是想核对哪笔演示订单的状态？"
PROMPTS = ("好的，我帮您查一下。", "我来核对一下。")
_ANSWERS = {
    OrderStatus.SHIPPED: "这笔演示订单已发货。",
    OrderStatus.PACKING: "这笔演示订单正在打包。",
    OrderStatus.NOT_FOUND: "没有找到这笔演示订单，请核对演示单号。",
    OrderStatus.UNAVAILABLE: "暂时无法查询演示订单，请稍后再试。",
}

_DIGITS = str.maketrans("零〇一幺二两三四五六七八九", "0011223456789")
_EXCLUDED = re.compile(r"验证码|短信|密码|账号|手机号|真实订单|不要查|不用查|别查|取消查询|不查了")
# 只容忍提示语和号码间的断句，避免把分开的数字拼成单号。
_ORDER = re.compile(r"(?:演示)?(?:订单(?:编?号)?|单号)(?:是|为)?[，,。.:：]?([0-9]{4})(?![\da-zA-Z]|[.-]\d)")
_POSITION = re.compile(
    r"(?:请问|请告诉我|停一下)?(?:刚才|刚刚|之前|刚)?"
    r"(?:(?:我打断你|我把你打断|你被我打断)(?:的?时候|时|之前|前)?)?"
    r"(?:你|您)?(?:刚才|刚刚|之前|刚)?(?:说|讲|播|读|念)(?:到哪(?:里|儿|个字|一句|个位置)?|了什么|的是什么)"
    r"(?:了|来着)?[啊呢呀吗]?"
)


def playback_question(utterance: str) -> bool:
    """只接受单一的播报位置追问，不能吞掉同时提出的业务请求。"""
    return bool(_POSITION.fullmatch(re.sub(r"[\s，,。！？!?]", "", utterance)))


def before_stop(history: tuple[Message, ...]) -> tuple[Message, ...]:
    """位置追问可跨过一轮停播及简短确认，不能跨过其他业务对话。"""
    if not history:
        return history
    end = len(history)
    if history[-1].role == "assistant":
        ack = re.sub(r"[\s，,。！？!?]", "", history[-1].text)
        if not re.fullmatch(r"(?:好的?|嗯|明白了?|收到)?(?:我?先?暂停一下|我?先?停(?:一下|下了|了)|不查了)?", ack):
            return history
        end -= 1
    if end and history[end - 1].role == "user":
        stop = history[end - 1].text.strip(" ，。！？")
        if stop in ("停", "停一下", "等一下", "先停一下", "暂停一下"):
            return history[:end - 1]
    return history


def confirmed_order(utterance: str, *, following_question: bool = False) -> str | None:
    """只信客户原话中的唯一四位单号。刚问过演示单号时也接受单独报号。"""
    text = re.sub(r"\s+", "", utterance).strip("。！？!?.")
    if _EXCLUDED.search(text):
        return None
    normalized = text.translate(_DIGITS)
    if following_question and re.fullmatch(r"[0-9]{4}", normalized):
        return normalized
    match = _ORDER.search(normalized)
    if not match or len(re.findall(r"\d{4,}", normalized)) != 1:
        return None
    return match[1]


def requests_demo_status(utterance: str) -> bool:
    """阻止模型在没有工具结果时直接声称查到演示状态。"""
    text = re.sub(r"\s+", "", utterance)
    return bool(
        not _EXCLUDED.search(text) and ("演示订单" in text or "演示单号" in text)
        and re.search(r"查|核对|状态|发货|打包|到哪|进度", text)
    )


def order_clarification(draft: str) -> str:
    """混选时只保留模型明确说明未查询、并核实客户选择的短问句。"""
    text = draft.strip()
    if re.fullmatch(r"(?:尚未|还没|未)查询(?:演示订单)?[，,][^。？！!?]{1,40}[?？]", text):
        if not re.search(r"发货|打包|快递|签收|到达|配送|已查|查到|[0-9]", text):
            return text
    return NOT_QUERIED


def order_answer(status: OrderStatus) -> str:
    return _ANSWERS[status]
