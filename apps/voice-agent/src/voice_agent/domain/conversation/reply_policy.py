"""调度回复的中文业务边界。仅检查即将交付的文本，不决定工具调用。"""

import re
from collections.abc import Iterator


# 查询、收费和分析不确定的回复需要跨模型片段检查。普通直答不等待句末。
_CONSULTATION = re.compile(r"查|核实|能否|能不能|可不可以|费|钱|[账帐][号户]|资格|地址|预算|上限|短信|门牌|密码|验证码|价格|迁移|覆盖")
# 普通直答也可能突然索取信息。遇到请求或敏感对象的起始字，转入跨片段检查。
_WATCH = re.compile(r"[请麻提告报发输账帐验密您收付安迁移新开实必需应价月帮为总每合另已把短门费加我一"
                    r"给说能方可出留念读是什哪登详具替以材设施服调初无不上]")
_REQUEST = re.compile(r"提供|告[诉知]|出示|报[一下给]|发送|发来|留下|说一下|输入|[念读]给|给(?:我|一下|下)|是多少|什么[号码]|哪[里个]|请说明")
_PRIVATE = re.compile(r"[账帐][号户]|登录名|验证码|密码|短信.{0,6}(?:数字|码)|门牌|(?:详细|具体|新|迁入)地址")
_DECLINE = re.compile(
    r"(?:无需|不必|不要|不用|请勿|不需要)[^，,]{0,10}?"
    r"(?:提供|告知|告诉|输入|发送|念给|读给|给)(?:我们?|一下|下)?"
)
_LOOKUP = re.compile(
    r"(?:我|帮您|为您|替您|给您|以便)(?:可以|能|来|帮您|为您|替您|给您|马上|先|再|进行|一下|已经|已)*"
    r"查(?:询|一下|看|到|下|过)"
)
_AMOUNT = r"([零〇一二三四五六七八九十百千万两\d.]+[元块])"
_FEE_ITEM = r"(?:移机|迁移|新装|安装|开通|上门|材料|设备|施工|服务|调试|初装)费"
_FEE = re.compile(
    _FEE_ITEM + r"|实付|必须支付|(?:需付|收取|应付|另交|加收|收费|价格|报价|总金额|总额|合计|总价|总共|一共|费用|每个?月只要)"
    r"(?![^，,。]{0,8}预算)[^，,。]{0,8}?" + _AMOUNT
)
_UNCERTAIN_FEE = re.compile(
    r"(?:无法确认|不能确定|不确定是否|是否有?|有无)(?:收取)?" + _FEE_ITEM + r"(?=[，,。？?]|$)"
)
_MONTHLY_PRICE = re.compile(r"(?:月费|月租|每月收费)(?:为|是|只需)?" + _AMOUNT)
_MONTHLY_BUDGET = re.compile(r"(?:月预算|预算每月)(?:为|是|改成|改为)?" + _AMOUNT)
_REFERENCE = re.compile(r"[那这]个(?!月|宽带|套餐|预约|申请)|另一[个项]|按(?:以前|之前|原来|上次)的(?:吧|了|[，。,\s]|$)")
_CHANGE = re.compile(r"保留|留着|撤[销回]|作废|取消|暂停|停[掉用办机]|恢复|改成|别改|维持|保持原|新增|不用了|办|开通|续费")
_OPPOSITE_CANCEL = re.compile(r"取消.{0,10}(?:别|不要|不想)取消")
_OPPOSITE_STOP = re.compile(r"停.{0,6}(?:别|不要|不想)停")
_UNKNOWN_TARGET = re.compile(r"(?:未|没|忘了)(?:说明|讲|说|指明).{0,8}哪[件项个]")
_CONFLICT = re.compile(r"别停错|不知道是不是同一|哪件.{0,6}记混|([办停开]).{0,5}(?:别|不想|不要)\1")
_COMPLETED = re.compile(r"已(?:经)?(?:为您|帮您|替您)?(?:停机|办理|开通|撤销|取消(?!预算|上限)|续费|提交申请)")
_RUSH = re.compile(r"(?<!不)赶时间|时间很?[紧短]|时间不[多够]|马上|赶[车飞机]|分钟|秒")
_BRIEF = re.compile(r"简[短明述要]|精简|短句|概括|扼要|只讲|只说|分钟内|秒内")
_KEY_POINTS = re.compile(r"重点|要点|关键|主要")
_EACH_COST = re.compile(r"(?:每|各|逐|所有|全部).{0,4}(?:费用|开销|支出|收费)")
_HARD_TO_HEAR = re.compile(r"听不清|听不懂|跟不上|太快|慢[点些一]|放慢")
_METHOD = re.compile(r"简[短明述]|重点|要点|逐[项条]|分[步点项]|先讲|先说|语速|时间|分钟|秒")
_SLOW = re.compile(r"放慢|慢[点些一讲说]|慢慢|说慢")
_ONE_QUESTION = re.compile(r"(?:一次|每次).{0,5}(?:一个|一件|一项|一问|一题)")
_QUESTION = re.compile(r"[?？]|请问|是否|哪[个项一]|[吗呢]$")
_ASSUMED_SEQUENCE = re.compile(r"(?:取消|停掉).{0,5}(?:后|再|又)(?:恢复|保留)|先.{0,12}再(?:取消|停)|先办|如何操作|怎么操作")
_END = re.compile(r"[。！？!?；;\n]")
_LEAD = re.compile(r"[^，,。！？!?；;\n]{1,8}[，,]")
_MAX_PENDING = 64


def ambiguous_operation(utterance: str) -> bool:
    """只用于检查回复。不能据此发起工具请求或推断业务对象。"""
    return bool(
        _OPPOSITE_CANCEL.search(utterance) or _CONFLICT.search(utterance) or _UNKNOWN_TARGET.search(utterance)
        or (_REFERENCE.search(utterance) and _CHANGE.search(utterance))
    )


class ReplyPolicy:
    """每次生成独立使用。普通片段直接交付，敏感句最多暂存 64 字。"""

    def __init__(self, utterance: str, *, clarify: bool = False, communication: bool = False):
        self._utterance = re.sub(r"\s", "", utterance)
        self._ambiguous = ambiguous_operation(self._utterance)
        self._clarify = clarify or self._ambiguous
        rushed = bool(_RUSH.search(self._utterance))
        self._communication = communication or (self._clarify and rushed)
        self._explain_before_question = rushed or (communication and bool(_METHOD.search(self._utterance)))
        self._slow_points = rushed and bool(_HARD_TO_HEAR.search(self._utterance))
        self._all_costs = rushed and bool(_EACH_COST.search(self._utterance))
        self._background = bool(re.search(r"(?:只|先).{0,5}(?:背景|现状)[。！!]*$", self._utterance))
        self._unknown_target = bool(_UNKNOWN_TARGET.search(self._utterance))
        self._question = "请问您指的是哪项业务，想怎么处理？"
        if _OPPOSITE_STOP.search(self._utterance) and "宽带" in utterance:
            self._question = "请问您希望暂停宽带还是保持开通？"
        elif self._unknown_target and "继续" in utterance:
            self._question = "请问您希望继续哪一项？"
        elif _OPPOSITE_CANCEL.search(self._utterance):
            subject = "续费" if "续费" in utterance else "这项业务"
            self._question = f"请问您希望保留还是取消{subject}？"
        elif "申请" in utterance and "预约" in utterance and "撤" in utterance:
            self._question = "请问您想撤回的是哪项申请？"
        elif "迁移" in utterance and "新装" in utterance and "别办" in utterance:
            self._question = "迁移和新装，您希望哪项业务先不办？"
        self._slow_questions = bool(
            not self._clarify and _SLOW.search(self._utterance) and _ONE_QUESTION.search(self._utterance)
            and not re.search(r"(?:不用|不必|不要|别).{0,3}慢", self._utterance)
        )
        self._check = (self._clarify or communication or self._slow_questions or self._background
                       or self._slow_points or self._all_costs or bool(_CONSULTATION.search(utterance)))
        self._pending = ""
        self._will_prefix = False
        self._explained = False
        self._replaced = False

    def _clarification(self, compact: str, text: str, *, force: bool = False) -> str | None:
        choice = re.search(r"还是|或者|哪[项个一件]|什么|分别", compact)
        assumes = (_ASSUMED_SEQUENCE.search(compact) or (self._ambiguous and not choice)
                   or (self._unknown_target and re.search(r"先.{0,4}哪|优先|顺序", compact))
                   or ("记混" in self._utterance and "哪" not in compact))
        answer = self._question if force or assumes or not _QUESTION.search(compact) else None
        if self._explain_before_question and not self._explained and not _METHOD.search(answer or compact):
            return "我会简明讲清要点，" + (answer or text)
        return answer

    def _explanation(self, compact: str) -> str | None:
        """只核对本轮明确提出的限制，避免直接重复上轮沟通偏好。"""
        if not _METHOD.search(compact) or re.search(r"预算|再见|不打扰", compact):
            return None
        if self._slow_points and not (_SLOW.search(compact) and _KEY_POINTS.search(compact)):
            return "我会用短句慢讲重点，每点说完停一下。"
        if self._all_costs and not (_BRIEF.search(compact) and re.search(r"逐|每|各|分项", compact)):
            return "我会逐项简述费用，最后一起核对有无遗漏。"
        return None

    def _fee_response(self) -> str:
        if re.search(r"先.{1,10}再.{0,8}(?:讲|说|介绍|说明|分条)", self._utterance):
            return "好的，我会按您指定的顺序讲解。"
        if self._communication:
            return "我会逐项简述，具体收费以官方明细为准。"
        return "具体收费请以官方明细为准。"

    def _review(self, text: str) -> str:
        compact = re.sub(r"[\s*_`]", "", text)
        answer = None
        request = _DECLINE.sub("", compact)
        asks_for_data = _PRIVATE.search(request) and _REQUEST.search(request)
        if asks_for_data or _LOOKUP.search(compact):
            answer = ("提醒您通过官方渠道核实，我无法代查业务。" if self._will_prefix
                      else "我无法代查业务，您可以通过官方渠道核实。")
        elif any(_COMPLETED.search(clause) and not _QUESTION.search(clause)
                 for clause in re.split(r"[，,]", compact)):
            answer = (self._clarification(compact, text, force=True) if self._clarify
                      else "我无法代办业务，请通过官方渠道办理。")
        elif price := _MONTHLY_PRICE.search(compact):
            budget = _MONTHLY_BUDGET.search(self._utterance)
            if budget and budget[1] == price[1]:
                answer = f"您的月预算是{price[1]}，实际资费请以官方明细为准。"
            else:
                answer = self._fee_response()
        elif _FEE.search(_UNCERTAIN_FEE.sub("", compact)):
            answer = self._fee_response()
        elif self._background and re.search(r"办理|优先|先处理", compact):
            answer = "明白了，请继续说。"
        elif self._clarify and (
            _CHANGE.search(compact) or re.search(r"已按|已确认|已记录|同一事项", compact)
            or self._unknown_target or (self._ambiguous and _QUESTION.search(compact))
            or (self._ambiguous and self._communication and _METHOD.search(compact))
        ):
            answer = self._clarification(compact, text)
        elif self._slow_points or self._all_costs:
            answer = self._explanation(compact)
        elif (self._slow_questions and _METHOD.search(compact)
              and not (_SLOW.search(compact) and _ONE_QUESTION.search(compact))):
            answer = "我会放慢语速，每次只问一个问题。"
        elif (self._communication and "费用" in self._utterance and "漏" in self._utterance
              and "费用" in compact and not re.search(r"逐|每|各|一项|全部|漏", compact)):
            answer = "我会逐项简述费用，最后一起核对有无遗漏。"
        self._will_prefix = False
        if answer is not None:
            self._replaced = True
            return answer
        self._explained |= bool(_METHOD.search(compact))
        return text

    def feed(self, text: str) -> Iterator[str]:
        if self._replaced:
            return
        self._pending += text
        while self._pending and not self._replaced:
            # 按字符位置确定审查起点，不能因模型分片不同提前放行“给我”等请求的首字。
            if not self._check:
                start = _WATCH.search(self._pending)
                cut = start.start() if start else len(self._pending)
                if cut:
                    part, self._pending = self._pending[:cut], self._pending[cut:]
                    yield self._review(part)
                    continue
            if not self._check and self._pending.startswith("我会"):
                self._pending = self._pending[2:]
                self._will_prefix = True
                yield "我会"
                continue
            end = _END.search(self._pending)
            # 无风险的短分句及时起播，即使下一个片段迟迟没有到达。
            lead = _LEAD.match(self._pending)
            if (lead and not (self._ambiguous or self._slow_questions or self._slow_points or self._all_costs)
                    and not any(pattern.search(lead[0]) for pattern in (
                        _CHANGE, _REQUEST, _PRIVATE, _FEE, _LOOKUP, _MONTHLY_PRICE, _COMPLETED, _METHOD,
                    ))):
                cut = lead.end()
            elif end and end.end() <= _MAX_PENDING:
                cut = end.end()
            elif len(self._pending) >= _MAX_PENDING:
                # 长句尾部可能只有请求或金额的一半，保留候选起点与下一片段一起检查。
                candidate = _WATCH.search(self._pending, _MAX_PENDING // 2, _MAX_PENDING)
                cut = candidate.start() if candidate else _MAX_PENDING
            else:
                return
            part, self._pending = self._pending[:cut], self._pending[cut:]
            yield self._review(part)

    def finish(self) -> str:
        text, self._pending = self._pending, ""
        return self._review(text) if text and not self._replaced else ""
