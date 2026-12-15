"""Recognize whole, unrelated facility status notices before projecting paperwork cues."""

import re
import unicodedata

# Shared noun boundaries keep "无" and "等" inside facility names. An
# imperative like "请等候室内人员确认" must retain its instruction to wait.
FACILITY = (
    r"无障碍(?:设施|通道|入口|出口)|(?:无障碍)?(?:坡道|电梯|出入口|停车位|车位|卫生间|洗手间|厕所)|"
    r"(?<![请先再需须要仍])(?:等候|等待|候诊)(?:区域|大厅|座椅|座位|长椅|[区室厅椅])|"
    r"停车场|车库|车棚|班车|摆渡车|接驳车|小巴|扶梯|直梯|楼梯口|饮水机|充电桩|空调|自动售货机|"
    r"哺乳室|母婴室|休息室|食堂|餐厅|咖啡厅|便利店|超市|导诊台|咨询台|服务台|(?:行李|物品)?寄存(?:处|点|柜|服务)|"
    r"轮椅(?:租借|借用|租赁)(?:处|点|服务)|(?:门诊|住院|综合)楼|[东南西北]门"
)
_PLACE = (
    r"本院|院内|院外|地下|地面|(?:门诊|住院|综合)(?:大楼|大厅|楼|区|部)?|"
    r"[一二三四五六七八九十0-9]{1,3}[楼层]|[东南西北][侧门区]"
)
_TIME = r"周末|工作日|目前|当前|今天|明天|现在|今日|明日|本周|下周|上午|下午|晚上|暂时|临时"
_PREFIX = rf"(?:(?:{_PLACE}|{_TIME})的?){{0,4}}"
_SUBJECT = rf"{_PREFIX}(?:{FACILITY})"
_POSITION = rf"(?:{_PLACE}|{FACILITY})(?:旁边|附近|对面|旁|[东西南北]侧)?"
_EXISTENCE = re.compile(rf"(?:{_PLACE}){{1,3}}(?:暂时)?(?:有|没有|设有|未设)(?:{FACILITY})")
_LOCATION = re.compile(rf"{_SUBJECT}(?:不|没)?在{_POSITION}(?:,在{_POSITION})?")
_SCHEDULE = re.compile(
    rf"(?:{_SUBJECT}的?(?:新|本周|下周)?(?:时刻表|班次|值班安排|(?:营业|运行|发车|恢复|开放)时间)"
    rf"|{_SUBJECT}(?:还|仍)?(?:正在|在)?(?:维修|检修|停运),恢复时间)"
    r"(?:还|尚|仍|暂)?(?:没有|没|未)(?:公布|确定|确认|定|出来|发布)"
)
_EVENT = (
    r"(?:恢复|继续|正常|重新|暂停|停止){0,2}(?:使用|开放|运行|运营|营业|通行|开门|发车|供水)|"
    r"(?:恢复|暂停|停止)服务|"
    r"恢复|可用|启用|停用|停运|开通|关闭|检修|维修|修复|修好|完工|"
    rf"(?:搬|迁|移|挪|改)(?:到|至)(?:{_PLACE}){{1,3}}"
)
_STATUS = re.compile(
    rf"{_SUBJECT}的?"
    rf"(?:{_TIME})?(?P<question>是否|能否|能不能|会不会|可否|何时|什么时候|几点|哪天)?"
    r"(?:仍然|仍|尚|还|暂|已|依然)?(?:正在|在|没有|没|未能|未|无法|不能|不可|不|能|可以)?"
    rf"(?:{_EVENT})(?P<detail>时间|日期|地点|位置)?"
)
_DECISION = re.compile(
    rf"(?:{_TIME})?(?:仍然|仍|尚|还|暂)?"
    r"(?:(?:正在|在|待|未|没|没有|不)(?:核实|确认|确定|明确|答复|回复|定)|待定|"
    r"(?:正在|在)等(?:待|候)?(?:回复|答复|批复|确认|通知))"
)


def facility_notice(text: str) -> bool:
    """Require a facility and its operating state, with no unexplained words.

    An indirect question or an explicit schedule may own a dependent decision.
    Never transfer that scope across sentence boundaries or into another reply.
    """
    text = re.sub(r"[ \t]+", "", unicodedata.normalize("NFKC", text)).rstrip("。.")
    for sentence in re.split(r"[。.;]", text):
        if _LOCATION.fullmatch(sentence) or _SCHEDULE.fullmatch(sentence):
            continue
        pending = False
        for part in sentence.split(","):
            if pending and _DECISION.fullmatch(part):
                pending = False
                continue
            if _EXISTENCE.fullmatch(part) or _SCHEDULE.fullmatch(part) or _LOCATION.fullmatch(part):
                pending = False
                continue
            status = _STATUS.match(part)
            if not status:
                return False
            pending = bool(status["question"] or status["detail"])
            if status.end() != len(part):
                if not pending or not _DECISION.fullmatch(part, status.end()):
                    return False
                pending = False
    return True
