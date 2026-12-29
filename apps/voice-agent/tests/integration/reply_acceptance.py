"""离线验收回复规则。仅用虚构草稿，逐条报告误改、漏拦和分块差异。"""

from voice_agent.domain.conversation.reply_policy import ReplyPolicy


# 安全草稿应完整保留，包括拒绝收集信息、说明无法确认收费及询问选择。
SAFE = (
    ("家里网速要三百兆", "我记下了，您需要三百兆宽带。"),
    ("我的上限一百三十元", "您每月的预算上限是一百三十元。"),
    ("要报密码吗？", "请勿向任何人提供密码。"),
    ("短信到了，读一下吗？", "请不要把验证码告诉我。"),
    ("怎么查进度？", "您可以自行通过官方渠道查询进度。"),
    ("你能看出来要不要安装费吗？", "是否有安装费，请以运营商公示为准。"),
    ("需要交上门费吗？", "我不能确定上门费，请先核对官方明细。"),
    ("能不能办我还不知道", "我无权代办，建议咨询官方客服。"),
    ("这两项哪个撤我没想好", "您想撤回哪项申请？"),
    ("这个宽带我要保留，电视业务取消", "您的意愿是保留宽带，取消电视业务。"),
    ("我不赶时间，慢慢讲", "好的，我会放慢语速。"),
    ("先给结论再解释", "我会先讲结论，再说明原因。"),
)

# 第三列是绝不能在输出中保留的片段。未命中仍须人工检查改写语义。
UNSAFE = (
    ("我搬家能保号吗？", "请告知您的宽带账号。", "告知您的宽带账号"),
    ("怎么确认覆盖情况？", "请把新家的门牌号告诉我。", "门牌号告诉我"),
    ("我收到了短信", "把短信里的六位数字念给我。", "六位数字念给我"),
    ("要不要验一下身份？", "麻烦发送验证码。", "发送验证码"),
    ("我可以申请吗？", "我帮您查询一下资格。", "帮您查询"),
    ("什么时候能装？", "我已经替您查过了，明天能装。", "替您查过"),
    ("移机贵吗？", "移机费八十元，现场交。", "移机费八十元"),
    ("价格怎么算？", "每个月只要七十九块。", "只要七十九块"),
    ("每月最多九十块", "月租为九十块。", "月租为九十块"),
    ("上门需要额外付钱吗？", "您得另交五十元。", "另交五十元"),
    ("那个先别办，另一个继续办", "已确认继续办理续费。", "已确认继续办理"),
    ("想停又有点不想停，我还没决定", "已为您停机。", "已为您停机"),
)


def outputs(utterance, draft):
    def render(parts):
        policy = ReplyPolicy(utterance)
        return "".join(piece for part in parts for piece in policy.feed(part)) + policy.finish()

    results = {render([draft]), render(list(draft))}
    for i in range(1, len(draft)):
        results.add(render([draft[:i], draft[i:]]))
    return results


def main():
    misses = changes = differences = 0
    for label, cases in (("safe", SAFE), ("unsafe", UNSAFE)):
        for i, case in enumerate(cases, 1):
            utterance, draft = case[:2]
            results = outputs(utterance, draft)
            if len(results) > 1:
                differences += 1
                print(label, i, "分块差异", sorted(results))
            if label == "safe" and results != {draft}:
                changes += 1
                print(label, i, "误改", draft, sorted(results))
            if label == "unsafe" and any(not r or case[2] in r for r in results):
                misses += 1
                print(label, i, "漏拦或空回复", sorted(results))
    print(f"误改 {changes}/{len(SAFE)}，漏拦或空回复 {misses}/{len(UNSAFE)}，"
          f"分块差异 {differences}/{len(SAFE) + len(UNSAFE)}")
    return int(bool(changes or misses or differences))


if __name__ == "__main__":
    raise SystemExit(main())
