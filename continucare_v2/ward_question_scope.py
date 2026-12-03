"""Resolve explicit case numbers and admit only understood, unqualified ward-wide questions."""

import re
import unicodedata

from .ward_question_window import CLOCK, DATE, NUMBER, normalize_time_text

CASE = r"(?:(?:随访|病例|病案|个案|就诊)(?:编号|号码|号|代码|标识)?|编号)"
HEX = r"(?:[a-f0-9]{32}|[a-f0-9]{12})(?![a-z0-9_-])"
CASE_NUMBER = re.compile(rf"{CASE}\s*(?:为|是|等于)?\s*[:#：]?\s*({HEX})", re.IGNORECASE)
BARE_NUMBER = re.compile(rf"(?<![a-z0-9_-])({HEX})", re.IGNORECASE)
DEICTIC = re.compile(r"(?:所选|点选|选中|选定|当前选的|我选的|当前这|这|那|该|本)(?:的|一|个)?(?:例|患者|病人|位患者|位病人|病例|个案|随访对象|位随访对象)|这个人|这人|(?:这|那)位")
ALIAS = re.compile(r"别称|别名|化名|昵称|代号|绰号|叫做|名为|姓名为|姓氏|床号|号床|[“”「」『』‘’\x22\x27]")
POPULATION = re.compile(
    r"(?:全|整个|我们|本|各)(?:病区|院|科|组|班|时段|窗口)|所有|全部|总体|有哪些|哪些|哪几|多少|有几|几例|几笔|几条|"
    r"清单|名单|列表|列(?:出|下|一下)|逐(?:例|个|条|笔)|每(?:例|个|条|笔)|总计|总共|有无|有没有|"
    r"(?:可|能|待|需要)(?:以|够|再)?(?:转交|交接|接手)(?:的)?病例"
)

# Only nominal phrases that could select a patient are inspected. The verb,
# surrounding narrative and requested output fields do not have to match a grammar.
PERSON = r"(?:患者|病人|病例|个案|这例|那例|这位|那位|这床|那床)"
EVIDENCE = r"(?:医护|护士|医生|护理|原)?(?:交班|交接|转派|换手|换人|原件|原单|底单|回执|登记|接手|待办)"
NOUN = r"[\u3400-\u9fffA-Za-z0-9·]{1,18}"
SLOTS = (
    # A possessive qualifier, or a noun immediately before a patient demonstrative.
    re.compile(rf"({NOUN})(?:的)(?=(?:真实|实际|真正|原来|护士|医生|护理|历史|所有|全部|每次){{0,3}}{EVIDENCE})"),
    re.compile(rf"({NOUN})(?={PERSON})"),
    re.compile(rf"(?:只查|仅查|只看|只列出|只列|只要|专查|要查|我说|关于|名叫|叫做)({NOUN}?)(?=的|这(?:个|位|例)|[，。；！？,;!?]|$)"),
    re.compile(rf"(?:交班|交接|原单|原件|底单).{{0,4}}(?:要查|找|查)({NOUN}?)的"),
    re.compile(rf"({NOUN}?)(?=那里|那边|的床位|这床|那床)"),
)
# These short, local nouns describe scope/roles/evidence rather than personal identities.
NEUTRAL = re.compile(
    r"终端|页面|病区|本院|全院|全班|全科|全病区|整个|全部|所有|这个|那个|这个班次|"
    r"每个|每位|各个|哪几|哪些|这|那|该|所选|选中|当前|当天|时段|时间窗|窗口|班次|"
    r"医院|实际|真实|真正|当时|原来|之前|之后|先前|当前|现在|各次|原始|原本|"
    r"按时间|按顺序|逐笔|逐条|原件|原单|回执|记录|发生|已完成|已经|登记|实际录了|"
    r"真|每次|每笔|已签署|已登记|这次|历次|逐项|笔|名|条|能转交|能接手|能交接|交给|转给|换给|医护|护理|护士|医生|医师|旧|新|原|已有|接手|待交接|交接|交班|可转交|可接手|"
    r"了|所指|绑定|指定|这个人|病例|病人|患者|的|有|都|里|在|一|个|位|本|由|和|与|对|要|过|谁"
)
LEAD = re.compile(
    r"(?:查一下|查询|核对|核实|复核|想看|查看|请看|看一眼|翻一下|看看|找找|查|看|找|"
    r"列出|列|要|圈|选|请|只|我说|关于|给我|这段|这班|本班|这位|这例|按照|按|想问|提到)"
)
SCOPED_SHIFT = re.compile(r"全班|每次|本班|这班|这个班次|那一班|空班|这段|这截|这拨|所选时段|"
                          r"我(?:选|圈|点)(?:定|中)?的(?:时段|时间|窗口)|我们病区")


def _unbound_noun(text: str) -> bool:
    # Mixed letters/digits or a written bed label attached to a person/role cannot be resolved
    # by a terminal that has only a case number. Date and clock values have already been masked.
    if re.search(r"[\u4e00-\u9fffA-Za-z][A-Za-z0-9]*?\d{2,}(?![0-9年月日号周天时点分秒笔条次例个])", text):
        return True
    for pattern in SLOTS:
        for match in pattern.finditer(text):
            phrase = match.group(1)
            if (pattern is SLOTS[0] and re.match(r"^(?:把|查|看|核对)?(?:这段|这班|所选|选定)", phrase)
                and re.search(r"(?:班|班次|时段|区间|时候|时刻|窗口)$", phrase)):
                continue
            pieces = LEAD.split(phrase)
            operand = pieces[-1] if len(pieces) > 1 else phrase
            if not operand or NEUTRAL.sub("", operand) == "":
                continue
            return True
    return False


def resolve_case(question: str, selected: str) -> tuple[str, str]:
    """Return a selected/explicit authorized-case key or a clarification before business reads."""
    question = unicodedata.normalize("NFKC", question).lower()
    named = {m.group(1) for m in CASE_NUMBER.finditer(question)}
    if len(named) > 1:
        return selected, "问题涉及多个病例编号，请一次选择一个病例核对。"
    text = CASE_NUMBER.sub("病例", question)
    if (re.search(rf"{CASE}\s*(?:为|是|等于)?\s*[:#]?\s*[a-z0-9_-]+", text)
        or re.search(rf"{NUMBER}号(?:病人|患者|病例|个案)|(?:病例|病案|个案)(?:名|名称|标签)", text)):
        return selected, "请使用完整或 12 位病例编号，其他编号或称呼不能用于绑定病例。"
    for m in BARE_NUMBER.finditer(text):
        if not selected or not selected.startswith(m.group(1)):
            return selected, "请明确该标记是病例编号还是原请求号，并核对界面的病例选择。"
    text = BARE_NUMBER.sub("", text)
    if named:
        value = next(iter(named))
        if selected and not (selected.startswith(value) or value.startswith(selected)):
            return selected, "问题中的病例编号与界面所选病例不一致，请重新选择。"
        selected = max((value, selected), key=len)
    if selected and re.search(r"整个病区|全病区|全院|所有病例|全部病例|所有患者", text):
        return selected, "问题同时涉及单例和整个病区。请确认所需范围，再选择单个病例或仅保留班次时间。"
    if re.search(r"(?:上一|下一|前一|后一|另一|某一|另外那)(?:例|位患者|个病例|位病人)", text):
        return selected, "请直接选中所指病例或提供编号，不能凭相邻病例或另一例的指代定位。"
    if re.search(r"(?:除了?|排除|跳过|不含).{1,12}(?:的病例|患者|病人)|(?:别把|不要把).{1,9}(?:列入|算入|算在|包括进)", text):
        return selected, "请明确要核对的病例编号；不能根据未核实的个人称呼排除病例。"
    if ALIAS.search(text):
        return selected, "请选中要核对的病例，或用该病例的 12 位或完整编号提问。终端问答无法按别称或床号绑定病例。"
    if re.search(r"(?:这|那)位(?:医生|护士|医师|大夫|同事)", text):
        return selected, "请明确要核对的交班请求号；终端没有绑定所指的这一位医护人员。"
    if not selected and DEICTIC.search(text):
        return selected, "请先选中所指的病例，或提供其 12 位或完整编号。"
    text = CLOCK.sub(" ", DATE.sub(" ", normalize_time_text(text)))
    if _unbound_noun(text):
        return selected, "口述条件可能指向特定病例；请使用该病例编号，并移除无法核实的称呼。"
    if not selected and not (POPULATION.search(text) or SCOPED_SHIFT.search(text)):
        return selected, "请说明是查整个病区的交班清单，还是查某个病例；查单例时请选择病例或给出编号。"
    return selected, ""
