"""Resolve explicit case numbers and admit only understood, unqualified ward-wide questions."""

import re
import unicodedata

from .ward_question_window import CLOCK, DATE, NUMBER, normalize_time_text

CASE = r"(?:(?:随访|病例|病案|个案|就诊)(?:编号|号码|号|代码|标识)?|编号)"
HEX = r"(?:[a-f0-9]{32}|[a-f0-9]{12})(?![a-z0-9_-])"
CASE_NUMBER = re.compile(rf"{CASE}\s*(?:为|是|等于)?\s*[:#：]?\s*({HEX})", re.IGNORECASE)
BARE_NUMBER = re.compile(rf"(?<![a-z0-9_-])({HEX})", re.IGNORECASE)
DEICTIC = re.compile(
    r"(?:所选|点选|选中|选定|当前选的|我选的|当前这|这|那|该|本)(?:的|一|个)?"
    r"(?:例|患者|病人|位患者|位病人|病例|个案|随访对象|位随访对象)|这个人|这人|"
    r"(?:这|那|该)(?:一)?(?:份|项|次)?(?:随访(?!号|编号)|回访)|"
    r"(?:这|那)(?:一)?位(?!医生|医师|大夫|护士|同事)"
)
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
RECORD_REFERENCE = re.compile(
    rf"({NOUN})\s*(?=(?:这|那|该)\s*(?:一\s*)?"
    rf"(?:笔|次(?!日|年|月|周)|单(?!独|纯)|(?:条|份)(?:的)?\s*(?={EVIDENCE}|改派|[，,。；;！？!?]|$)))"
)
RECORD_LOOKUP = re.compile(
    r"^(?:请|麻烦|劳烦|帮我|替我|我想|想|顺便|顺手|再|先){0,3}"
    r"(?:查一下|找一下|看一下|核对一下|核一下|对一下|查询|核对|复核|核实|查看|翻一下|翻翻|看看|找找|查|找|看|翻)"
)
HISTORY_ONLY = re.compile(r"(?<![不别])(?<!不要)(?<!不用)(?<!不必)(?:只|仅)(?:查|查看|核对|看)"
                          r"(?:历史|既往)(?:交班|交接|改派|转派)(?:记录|原件|登记|回执)")
SLOTS = (
    # A qualifier attached to a patient or to a particular entry in the register.
    re.compile(rf"({NOUN})(?:的)(?=(?:真实|实际|真正|原来|护士|医生|护理|历史|所有|全部|每次){{0,3}}{EVIDENCE})"),
    re.compile(rf"({NOUN})(?={PERSON})"),
    re.compile(rf"(?:只查|仅查|只看|只列出|只列|只要|专查|要查|我说|关于|名叫|叫做)({NOUN}?)(?=的|这(?:个|位|例)|[，。；！？,;!?]|$)"),
    re.compile(rf"(?:交班|交接|原单|原件|底单).{{0,4}}(?:要查|找|查)({NOUN}?)的"),
    re.compile(rf"({NOUN}?)(?=那里|那边|的床位|这床|那床)"),
    RECORD_REFERENCE,
)
# These short, local nouns describe scope/roles/evidence rather than personal identities.
NEUTRAL = re.compile(
    r"终端|页面|病区|本院|全院|全班|全科|全病区|整个|全部|所有|这个班(?:次)?|这个|那个|"
    r"每个|每位|各个|哪几|哪些|这|那|该|所选|选中|当前|当天|时段|时间窗|窗口|班次|"
    r"医院|实际|真实|真正|当时|原来|之前|之后|后来|先前|过去|当前|现在|各次|原始|原本|"
    r"按时间|按顺序|逐笔|逐条|原件|原单|回执|记录|发生|已完成|已经|登记|实际录了|"
    r"真|每次|每笔|已签署|已登记|这次|历次|逐项|笔|名|条|能转交|能接手|能交接|交给|转给|换给|医护|护理|护士|医生|医师|旧|新|原|已有|接手|待交接|交接|交班|可转交|可接手|"
    r"了|所指|绑定|指定|这个人|病例|病人|患者|随访|回访|的|有|都|里|在|一|个|位|份|本|由|和|与|对|要|过|谁"
)
LEAD = re.compile(
    r"(?:查一下|查询|只核对|只核|核对一下|核对|核实|复核|对一下|对一对|想看|查看|请看|看一眼|翻一下|翻一翻|翻翻|看看|找一下|找找|查|看|找|"
    r"列出|挑出|筛出|列|要|圈|选|请|只|单说|就说|说说|我说|关于|告诉我|给我|这段|这班|本班|这位|这例|按照|按|我想知道|想知道|想问|提到)"
)
OBJECT_CUE = re.compile(r"^(?:(?:逐(?:笔|条|个|例)|按(?:时间|顺序))?(?:把|将))")
SCOPED_SHIFT = re.compile(r"全班|整班|每次|本班|这班|这个班(?:次)?|那一班|空班|这段|这截|这拨|所选时段|"
                          r"我(?:选|圈|点)(?:定|中)?的(?:时段|时间|窗口)|我们病区")
PATIENT_GROUP = r"(?:哪(?:些|几(?:位|名|例|个)?|位|名|例|个)|多少(?:位|名|例|个)?|(?:每|各)(?:位|名|例|个)|所有|全部)"
TRANSFER_SUBJECT = (
    r"(?:把|将)?(?:(?:全|本|整个|我们)?病区|全班|这班|整班|班内)?"
    r"(?:护士|护理|医生|医师|医护)?(?:以前|之前|此前|已经|曾经|实际|确实)?"
    r"(?:换(?:过|了|人)|换(?=负责人|责任人)|改派|转派|交班|交接)(?:人|负责人|责任人|护士|医生|医师)?"
)
PATIENT_QUESTION = re.compile(rf"(?:(?:{TRANSFER_SUBJECT})?(?:的)?(?:是|有|为))?{PATIENT_GROUP}")
BOUND_PATIENT = re.compile(
    r"(?:(?:手上|手里|眼前|页面上|界面上)(?:的)?|"
    r"(?:(?:当前|刚|刚刚|现在)(?:已经)?(?:打开|点开|点进|选中|选定)的))"
    r"(?:(?:这|那)(?:一)?(?:个|位|例)?)?$"
)
CASE_NAVIGATION = re.compile(r"(?:我)?(?:自己)?(?:再|先)?(?:点|选|打开)(?:一下)?")
QUEUE_SUBJECT = re.compile(
    rf"(?:有?{PATIENT_GROUP})?(?:(?:还|尚|仍|一直|正)?(?:在|有|留在|挂在)?(?:待办|工作队列)(?:里|中|内|上)?|"
    r"(?:又|也|还|仍|尚|确实)?(?:有)?(?:(?:合适|合格|符合条件|有资格)的)?(?:人|护士|护理人员)"
    r"(?:能(?:够)?|可(?:以)?|有资格)(?:来)?(?:接手|接班|接管|接)|"
    r"(?:现在|当前|此刻|眼下)?(?:能(?:够)?|可(?:以)?|待|适合)(?:转交|转派|转出|移交|挪交|接班|接手)"
    r"(?:给)?(?:护士|护理人员)?)的?"
)
DEICTIC_QUEUE_QUALIFIER = re.compile(
    rf"(?:{LEAD.pattern}){{0,3}}(?:{DEICTIC.pattern})(?:现在|当前|此刻|眼下)?"
    r"(?:能(?:够)?|可(?:以)?)(?:转交|转派|移交)(?:给)?(?:护士|护理人员)"
)
BOUND_HISTORY_CLAUSE = re.compile(
    rf"(?:请|我想|我)?(?:{DEICTIC.pattern})?{HISTORY_ONLY.pattern}(?:就好|就行)?|"
    rf"(?:请问|想问|想知道)?(?:{DEICTIC.pattern})(?:以前|之前|曾经|先前|过去)(?:是否)?(?:有没有|没有|有|没)人"
    r"(?:来)?(?:顶班|替班|代班|兜底|补位){1,2}(?:过)?(?:吗|么|没有|没|了吗|了)?"
)
TRANSFER_QUALIFIER = re.compile(TRANSFER_SUBJECT)
QUEUE_QUALIFIER = re.compile(r"(?:但|且|又|也)?(?:还|仍|确实|真的)?(?:有没有|有)(?:合适|合格|符合条件|有资格)")
RECORD_QUALIFIER = re.compile(
    r"(?:(?:本|这|全|整)班(?:次)?|(?:这|该)(?:个)?时段)?(?:先前|原先|原本|原来|之前|当初|当时|以前)|"
    r"(?:(?:本|这|全|整)班(?:次)?|(?:这|该)(?:个)?时段)?(?:护士|护理|医生|医师|医护)?"
    r"(?:已|已经|确实|曾经|先前|实际)?(?:交|转|移交|转交|交接|改派|换手|改手)(?:过|完|了)的?"
)
TIME_LABEL = re.compile(rf"{DATE.pattern}|昨(?:天|日|白班|早班|晚班|夜班)|前天|今天|这(?:个)?班(?:次)?|本班(?:次)?")
TIME_LOOKUP = re.compile(r"^(?:(?:请|只|帮我|麻烦)?(?:捞|翻查|核查|查找|查询|核对)(?:一下)?|"
                         r"我(?:说的|指的|选的|圈的|划的|框的|定的)(?:是)?|照(?:着)?|按照|按|以|从|自|到|至|"
                         r"开始时间(?:是|为)?|截止时间(?:是|为)?)")
TIME_LABEL_SUBJECT = re.compile(rf"({NOUN})\s*$")
SHIFT_REQUEST_JOIN = re.compile(rf"{EVIDENCE}(?:的)?(?:和|及|以及|还有|另外)$")


def _unbound_time_subject(text: str) -> bool:
    """A name next to a shift or date is a constraint even when a case was selected."""
    text = CLOCK.sub(" ", text)
    last = 0
    for label in TIME_LABEL.finditer(text):
        subject = TIME_LABEL_SUBJECT.search(text[last:label.start()])
        last = label.end()
        if not subject:
            continue
        operand = subject.group(1)
        if SHIFT_REQUEST_JOIN.search(operand) and re.match(r"(?:有哪些|哪些|哪几|还有)", text[label.end():]):
            continue
        phrase = TIME_LOOKUP.sub("", RECORD_LOOKUP.sub("", operand)).removesuffix("北京时间")
        if NEUTRAL.sub("", OBJECT_CUE.sub("", phrase)):
            return True
    return False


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
            operand = (RECORD_LOOKUP.sub("", phrase) if pattern is RECORD_REFERENCE else LEAD.split(phrase)[-1])
            operand = OBJECT_CUE.sub("", operand)
            if not operand or NEUTRAL.sub("", operand) == "":
                continue
            if pattern is SLOTS[1] and (PATIENT_QUESTION.fullmatch(operand) or BOUND_PATIENT.fullmatch(operand)
                                        or QUEUE_SUBJECT.fullmatch(operand) or CASE_NAVIGATION.fullmatch(phrase)
                                        or CASE_NAVIGATION.fullmatch(operand)):
                continue
            if pattern is SLOTS[0] and TRANSFER_QUALIFIER.fullmatch(operand):
                continue
            if pattern is SLOTS[0] and QUEUE_QUALIFIER.fullmatch(operand):
                continue
            if (pattern is SLOTS[0] and text.startswith("的待办", match.end(1))
                    and DEICTIC_QUEUE_QUALIFIER.fullmatch(phrase)):
                continue
            if pattern is RECORD_REFERENCE and RECORD_QUALIFIER.fullmatch(operand):
                continue
            if pattern is SLOTS[2] and operand in ("一下", "一遍"):
                continue
            # An explicit source does not resolve the subject of another clause.
            if (pattern is SLOTS[2] and HISTORY_ONLY.fullmatch(text, *match.span())
                    and all(BOUND_HISTORY_CLAUSE.fullmatch(clause) for clause in re.split(r"[，,。;；?!？！]\s*", text.strip())
                            if clause)):
                continue
            if pattern is SLOTS[4] and re.fullmatch(r"(?:但|而|至于)(?:护士|护理|医生|医师|医护)", operand):
                continue
            return True
    return False


def resolve_case(question: str, selected: str) -> tuple[str, str]:
    """Return a selected/explicit authorized-case key or a clarification before business reads."""
    question = unicodedata.normalize("NFKC", question).lower()
    named = {m.group(1) for m in CASE_NUMBER.finditer(question)}
    if len(named) > 1:
        return selected, "问题涉及多个病例编号，请一次选择一个病例核对。"
    text = CASE_NUMBER.sub(" ", question)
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
    if re.search(r"(?:原来|原先|本来|之前)(?:的)?那(?:一)?位", text):
        return selected, "请指明原来那位是哪个病例或哪位医护人员，再核对病例编号或交班请求号。"
    if not selected and DEICTIC.search(text):
        return selected, "请先选中所指的病例，或提供其 12 位或完整编号。"
    text = normalize_time_text(text)
    if _unbound_time_subject(text):
        return selected, "班次或日期旁的称呼无法核实。请以病例编号定位，并移除未经核实的称呼。"
    text = CLOCK.sub(" ", DATE.sub(" ", text))
    if _unbound_noun(text):
        return selected, "口述条件可能指向特定病例；请使用该病例编号，并移除无法核实的称呼。"
    if not selected and not (POPULATION.search(text) or SCOPED_SHIFT.search(text)):
        return selected, "请说明是查整个病区的交班清单，还是查某个病例；查单例时请选择病例或给出编号。"
    return selected, ""
