import pytest

from voice_agent.domain.conversation.order import (
    NOT_QUERIED, OrderStatus, confirmed_order, order_answer, order_clarification,
)


@pytest.mark.parametrize("text, expected", [
    ("帮忙查一下演示订单 1001。", "1001"),
    ("请查一下演示订单。1002。", "1002"),
    ("查演示单号是。幺 零 零 三。", "1003"),
    ("查订单号. 0012.", "0012"),
    ("请查演示订单。10。02。", None),
    ("请查演示订单。100。", None),
    ("查演示订单。1002。改查1003。", None),
    ("查演示订单。1002.3", None),
    ("查演示订单。预算1002。", None),
    ("查演示订单。1002。是验证码。", None),
    ("查订单号一零零二", "1002"),
    ("我的单号是幺 零 零 三", "1003"),
    ("订单1001和1002", None),
    ("演示订单1001，改成订单1002", None),
    ("演示订单10011", None),
    ("查订单1001A", None),
    ("查订单1001-2", None),
    ("短信验证码1001", None),
    ("不用查订单1001了", None),
    ("查订单，预算1001", None),
    ("帮我查演示订单", None),
    ("1001", None),
])
def test_confirmed_order(text, expected):
    assert confirmed_order(text) == expected


def test_only_bare_number_can_answer_clarification():
    assert confirmed_order("一零零一。", following_question=True) == "1001"
    assert confirmed_order("10。02。", following_question=True) is None
    assert confirmed_order("是的。", following_question=True) is None
    assert confirmed_order("密码1001", following_question=True) is None


def test_distinct_demo_results():
    texts = {order_answer(status) for status in OrderStatus}
    assert len(texts) == len(OrderStatus)
    assert all("演示" in text for text in texts)


def test_mixed_clarification_never_announces_status():
    safe = "尚未查询演示订单，您是想查询还是取消？"
    assert order_clarification(safe) == safe
    assert order_clarification("尚未查询，这笔已经发货对吗？") == NOT_QUERIED
    assert order_clarification("已发货。") == NOT_QUERIED
