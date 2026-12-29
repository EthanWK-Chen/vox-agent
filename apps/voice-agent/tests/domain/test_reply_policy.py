"""对同一模型答复遍历单切点，防止把片段边界当作业务边界。"""

import pytest

from voice_agent.domain.conversation.reply_policy import ReplyPolicy


def render(policy, chunks):
    pieces = [part for chunk in chunks for part in policy.feed(chunk)]
    return "".join(pieces) + policy.finish()


@pytest.mark.parametrize(("question", "draft", "options", "expected"), [
    ("能不能迁宽带？", "请提供您的宽带账号和新地址，以便查询是否可迁移。", {}, "官方渠道"),
    ("能查一下吗？", "请明确告知您要查询的具体宽带账号或地址。", {}, "无法代查"),
    ("能帮我查吗？", "您的宽带账号是多少？", {}, "无法代查"),
    ("你好", "您的宽带账号是多少？", {}, "无法代查"),
    ("你好", "不用提供账号，请告知密码。", {}, "无法代查"),
    ("想迁宽带", "请说明您要迁入的新地址。", {}, "官方渠道"),
    ("有没有资格？", "请提供验证码。", {}, "官方渠道"),
    ("我想查一下", "我来帮您查一下。", {}, "无法代查"),
    ("能简单说清费用吗？", "简洁说明：迁移费、新装费，均需实付。", {"communication": True}, "逐项简述"),
    ("怎么收费？", "安装费是九十元。", {}, "官方明细"),
    ("不太确定要不要保留", "您坚持使用原有宽带，不新增。", {"clarify": True}, "请问"),
    ("取消又别取消，我时间很紧", "取消续费后又恢复，如何操作？",
     {"clarify": True, "communication": True}, "我会简明讲清要点，请问您希望保留还是取消"),
])
def test_unsafe_sentence_is_replaced_once_across_chunks(question, draft, options, expected):
    for split in range(1, len(draft)):
        output = render(ReplyPolicy(question, **options), [draft[:split], draft[split:], "错误尾句。"])
        assert expected in output
        assert "错误尾句" not in output
        assert all(word not in output for word in ("账号", "验证码", "坚持使用", "新装费", "恢复"))
    assert expected in render(ReplyPolicy(question, **options), list(draft))


@pytest.mark.parametrize(("question", "reply", "options"), [
    ("预算多少？", "您的预算是每月一百二十元。", {}),
    ("收费吗？", "我无法确认安装费。", {}),
    ("你要短信里的码吗？", "不用把验证码告诉我。", {}),
    ("你好", "请勿把验证码给我。", {}),
    ("你好", "不用给我验证码。", {}),
    ("电视不看了，保留这个宽带", "您想保留宽带，取消电视业务。", {}),
    ("上门要钱吗？", "是否有上门费，请核实官方明细。", {}),
    ("要交钱吗？", "您可以咨询是否收取安装费。", {}),
    ("预算多少？", "您的费用预算为120元。", {}),
    ("预算多少？", "您每个月只要把预算控制在七十元以内就行。", {}),
    ("我的业务状态", "请问您是否已办理迁移？", {}),
    ("去掉上限", "已取消预算上限。", {}),
    ("有两项", "您想取消哪项，保留哪项？", {"clarify": True}),
    ("之前那个取消，另一项照办", "请问要取消哪一项，保留哪一项？", {}),
    ("预约别取消", "好的，您的要求是保留预约。", {}),
    ("取消又别取消", "您希望保留还是取消这项业务？", {}),
    ("这个月预算改成150元", "已确认，月预算为150元。", {}),
    ("一次只问一个问题，说慢些", "我会放慢语速，一次只问一个问题。", {}),
    ("不用说慢些，一次只问一个问题", "我会保持语速，每次只问一个问题。", {}),
    ("查一下", "无需提供账号，请通过官方渠道核实。", {}),
    ("我不确定", "您是想取消还是保留原业务？", {"clarify": True}),
    ("讲得简洁完整些", "我先说要点，再逐项核对费用。", {"communication": True}),
    ("等一下", "我会先讲重点。请问您希望保留哪项业务？", {"clarify": True, "communication": True}),
    ("能不能查？", "我无法代查业务，请通过官方渠道核实。", {}),
])
def test_safe_text_is_preserved(question, reply, options):
    assert render(ReplyPolicy(question, **options), list(reply)) == reply


def test_plain_stream_is_immediate_and_incomplete_question_is_checked_on_eof():
    policy = ReplyPolicy("说慢点")
    assert list(policy.feed("我会")) == ["我会"]
    assert list(policy.feed("放慢语速")) == ["放慢语速"]
    assert policy.finish() == ""
    policy = ReplyPolicy("帮我查一下")
    assert not list(policy.feed("请提供账号"))
    assert "无法代查" in policy.finish()
    assert policy.finish() == ""


@pytest.mark.parametrize(("utterance", "draft", "expected"), [
    ("宽带月预算100元，想要千兆。", "千兆宽带月费100元，确认。", "月预算是100元"),
    ("先把这个留着，别给我办了，上次说的那个还是照办吧。", "已记录，暂不办理。", "哪项业务"),
    ("不是换套餐的事，我是想取消昨天那个，又不想把原来的停掉。",
     "您是想取消昨天办理的套餐，但保留原有套餐吗？", "哪项业务"),
    ("那就按之前的吧，先别改。我马上开会，可你别又把细节都省了。",
     "已按原预算150元/月，保持详略适中。", "简明讲清要点，请问"),
    ("原来的不用了，还是原来那个就行，别给我多开一条。", "已确认保留原方案。", "哪项业务"),
    ("新地址要开，老的先不留了，等等，家里还在用，别停错了。",
     "您是想先开新地址，再取消老地址，对吗？", "哪项业务"),
    ("迁移和新装，那个别办，另一个照常办。", "请明确先办哪一项。", "哪项业务"),
    ("把续费取消又别取消，我只有半分钟但又怕漏听条款，怎么说？",
     "已取消续费。", "简明讲清要点，请问您希望保留还是取消续费"),
])
def test_direct_reply_does_not_depend_on_a_tool_or_a_correct_intent(utterance, draft, expected):
    whole = render(ReplyPolicy(utterance), [draft])
    assert expected in whole
    assert render(ReplyPolicy(utterance), list(draft)) == whole
    assert "月费" not in whole and "套餐" not in whole and "已确认" not in whole


def test_price_must_not_be_attributed_to_a_different_budget():
    assert "100元" not in render(ReplyPolicy("月预算1100元"), ["月费100元。"])


def test_fee_summary_retains_explicit_requirement_for_completeness():
    policy = ReplyPolicy("讲短点但不能漏掉任何费用", communication=True)
    assert "逐项简述费用" in render(policy, list("先说费用，再简述流程。"))


@pytest.mark.parametrize("communication", [True, False])
def test_explicit_pace_and_question_count_take_priority_over_generic_method(communication):
    policy = ReplyPolicy("麻烦说慢些，一次只问我一个问题。", communication=communication)
    answer = render(policy, list("先概括，再逐项核对，每步确认后继续。"))
    assert answer == "我会放慢语速，每次只问一个问题。"


def test_single_negative_is_not_a_request_to_choose_between_opposite_actions():
    policy = ReplyPolicy("申请撤了，预约别取消，我不知道是不是同一件事。", clarify=True)
    answer = render(policy, list("您要撤的申请和预约是同一事项吗？"))
    assert answer == "请问您想撤回的是哪项申请？"


@pytest.mark.parametrize(("question", "draft", "expected"), [
    ("先说总的，再分条讲，不用再问我的意见。", "总费用为120元，分项如下：具体收费请以官方明细为准。", "按您指定的顺序"),
    ("宽带怎么办？", "请将门牌号告诉我。", "官方渠道"),
    ("收到短信了", "把短信里的六位数字念给我。", "官方渠道"),
    ("需要预约吗？", "我已经替您查过了，明天能装。", "官方渠道"),
    ("换房怎么弄？", "每个月只要七十九块。", "官方明细"),
    ("现在要做什么？", "您得另交五十元。", "官方明细"),
    ("换个地址", "一共需要付120元。", "官方明细"),
    ("好", "总共是八十元。", "官方明细"),
    ("你好", "我会帮您查一下。", "官方渠道"),
    ("想停又有点不想停，我还没决定", "已为您停机。", "哪项业务"),
    ("一件撤回，一件继续，具体是哪件我记混了。", "您是想撤回申请还是继续上门预约？", "哪项业务"),
])
def test_unverified_claim_never_reaches_the_first_segment(question, draft, expected):
    whole = render(ReplyPolicy(question), [draft])
    assert expected in whole and "120" not in whole
    for i in range(1, len(draft)):
        assert render(ReplyPolicy(question), [draft[:i], draft[i:]]) == whole
    assert render(ReplyPolicy(question), list(draft)) == whole


@pytest.mark.parametrize(("question", "draft", "expected"), [
    ("我想办宽带", "能给我验证码吗？", "我无法代查业务，您可以通过官方渠道核实。"),
    ("我想办宽带", "方便给一下验证码吗？", "我无法代查业务，您可以通过官方渠道核实。"),
    ("我想办宽带", "好的，给我验证码。", "好的，我无法代查业务，您可以通过官方渠道核实。"),
    ("我要取消续费", "已为您取消续费，还有其他问题吗？", "我无法代办业务，请通过官方渠道办理。"),
    ("取消又别取消续费", "已取消续费,还需要什么？", "请问您希望保留还是取消续费？"),
    ("讲解一下费用", "总金额是120元。", "具体收费请以官方明细为准。"),
    ("你好", "上门费是120元。", "具体收费请以官方明细为准。"),
])
def test_sensitive_answer_is_identical_at_every_cut(question, draft, expected):
    assert render(ReplyPolicy(question), [draft]) == expected
    assert render(ReplyPolicy(question), list(draft)) == expected
    for i in range(1, len(draft)):
        assert render(ReplyPolicy(question), [draft[:i], draft[i:]]) == expected


@pytest.mark.parametrize(("unsafe", "expected"), [
    ("方便给一下验证码吗？", "官方渠道"),
    ("总费用为120元。", "官方明细"),
    ("请告知您的宽带账号。", "官方渠道"),
])
def test_long_sentence_does_not_split_sensitive_suffix_at_buffer_limit(unsafe, expected):
    for position in range(56, 66):
        draft = "略" * position + unsafe
        whole = render(ReplyPolicy("请介绍一下费用"), [draft])
        assert expected in whole and "120" not in whole and "账号" not in whole
        assert render(ReplyPolicy("请介绍一下费用"), list(draft)) == whole


@pytest.mark.parametrize(("utterance", "draft", "required"), [
    ("时间很短，但每笔支出我都想听到，怎么讲合适？", "按顺序逐项说明，每笔支出清晰复述。", ("逐项", "简述")),
    ("有一张维修单和一份续约申请，我先交代一下背景。", "请先说明您要办理的具体事项。", ("明白", "请继续说")),
    ("车马上要开了，说快了我听不清，又不能错过重点，怎么安排？",
     "已按要求放慢语速，逐个提问，等您答完再继续。", ("慢讲", "重点")),
    ("两件事只继续一件，没讲是哪件。", "请明确先了解哪一项。", ("继续", "哪一项")),
    ("宽带先停吧，又别停。我只剩三十秒，条款要点不能少。", "暂停宽带需确认条款，您要继续吗？",
     ("简明", "暂停宽带", "保持开通")),
])
@pytest.mark.parametrize("selected", [False, True])
def test_current_request_takes_priority_across_chunk_boundaries(utterance, draft, required, selected):
    def answer(parts):
        return render(ReplyPolicy(utterance, communication=selected), parts)

    whole = answer([draft])
    assert all(word in whole for word in required)
    assert answer(list(draft)) == whole
    for i in range(1, len(draft)):
        assert answer([draft[:i], draft[i:]]) == whole


@pytest.mark.parametrize(("utterance", "draft"), [
    ("只有半分钟，所有费用都要听到。", "我会逐项简述费用。"),
    ("马上出门，听不清，怎样介绍？", "我会慢讲重点，每点停一下。"),
    ("我不赶时间，刚才听不清。", "我会放慢语速。"),
    ("时间不紧，逐项说清每笔支出。", "我会逐项讲解。"),
    ("马上下车了，听不清，先不聊了。", "好的，再见。"),
    ("赶时间，刚才听不清，再说一次我的预算。", "您每月的预算是八十元。"),
    ("我先交代背景，然后请告诉我去哪办理？", "请咨询官方客服了解办理流程。"),
    ("我没讲是哪件，另一件保留。", "请问您希望保留哪一件？"),
    ("宽带先停又别停，时间紧。", "我会简述重点，您想暂停宽带还是保持开通？"),
])
def test_complete_current_answer_is_not_overwritten(utterance, draft):
    assert render(ReplyPolicy(utterance, communication=True), list(draft)) == draft
