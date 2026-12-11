"""Read-only hospital handoff questions with an evidence-selected tool policy."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from importlib.resources import files
from typing import TYPE_CHECKING

from .pilot_cadence import SHANGHAI
from .pilot_handoff_register import read_handoff_register
from .pilot_plan_register import register_visit
from .pilot_shift import HandoffSnapshot, _window_time, read_shift_window
from .store import WorkflowError, utc_now
from .ward_question_learning import (
    READ_ONLY_TAIL,
    predict_evidence_intents,
    ward_question_routes_version,
)
from .ward_question_scope import HISTORY_ONLY
from .ward_question_targets import explicit_scope_conflict, resolve_targets
from .ward_question_window import NUMBER, align_window, number

if TYPE_CHECKING:
    from .pilot_store import PilotStore


# The router selects a read tool. These fixed boundaries apply to both comparison arms.
MAX_PAGES = 4
HANDOFF = r"交班|交接|交办|交给|转给|交出去|移交|转交|转派|改派|换人|换手|易手|接班|接手|转手|接过|接走|调换|接任|签收|接管|另派|接替"
CAN_ACCEPT = (r"(?:能不能|可不可以|能否|可否|够不够格|有没有(?:权限|资格)|(?<!不)(?<!没)能(?:够)?|(?<!不)可(?:以)?|"
              r"(?<!没)有(?:权限|资格)|(?<!不)符合(?:条件)?|(?<!不)适合)")
RECIPIENT = r"(?:谁|哪(?:位|个|名|些)(?:护士|人|同事)?)"
NURSING_PEER = r"(?:别人|(?:别的|其他|另一(?:位|名|个))?(?:护士|护理(?:人员|同事)|同事))"
ONWARD_ACTION = rf"(?:往|向)(?:下|外|{NURSING_PEER}(?:那(?:边|儿|里))?)(?:再)?(?:交|移|转|挪)"
NEXT_ACTION = rf"(?:{HANDOFF}|{ONWARD_ACTION}|挪交|换给|接下|接过来|接过去|接|转出|转走|转给|转(?!院|诊|归|运))"
CONTINUE_WORK = r"(?:来)?(?:接(?:着跟(?:进)?|着处理|手|管|替)|继续(?:跟(?:进)?|处理)|顶班)"
CANDIDATE = re.compile(
    rf"(?:{CAN_ACCEPT}|尚待|待|需要?|尚未|还没(?:有人|人)?|等待|等着|等人|等(?:护士|同事))"
    rf"(?:再|被|直接|马上|立即|办理|安排|进行|让人|来)?{NEXT_ACTION}|"
    rf"(?:如果|假如|要是)(?:现在|还|想|要|得|需要|准备)*{NEXT_ACTION}(?:给)?{RECIPIENT}|"
    rf"{CAN_ACCEPT}(?:让|由){NURSING_PEER}{CONTINUE_WORK}|"
    rf"(?:值不值得|要不要|该不该|用不用|是不是(?:也|还)?得)(?:再|另|考虑)?{NEXT_ACTION}|"
    r"哪(?:些|几例)(?:病例)?(?:还)?要(?:交出去|转出去|换人接手)|还等着(?:谁|护士|人)?(?:来)?接|待转的|可转的|候选|"
    r"(?<!没)(?:有|具备|符合)(?:接班|接手|接替)(?:资格|条件)|"
    r"(?:有没有|(?<!没)有)(?:合适|合格)的(?:接班|接手)(?:人|护士)"
)
CANDIDATE_PERSON = re.compile(
    rf"{RECIPIENT}.{{0,7}}{CAN_ACCEPT}.{{0,3}}接|"
    rf"(?:换给|转给|交给|派给|移交给|转交给){RECIPIENT}|"
    rf"{CAN_ACCEPT}(?:给|由){RECIPIENT}|"
    rf"{CAN_ACCEPT}(?:让|由){RECIPIENT}{CONTINUE_WORK}|"
    r"(?:候选|能接手|可接手)(?:的)?(?:人|护士).{0,8}(?:是谁|姓名|名字|名单)"
)
GENERIC_ELIGIBILITY = re.compile(
    rf"(?:请把|请将|把|将)?{CAN_ACCEPT}(?:转给|交给|移交给|转交给|换给)(?:别人|(?:其他|别的)(?:人|护士|同事)|另一(?:位|名|个)(?:护士|同事))(?=的病例)"
)
CLAUSE = re.compile(r"[，,。;；?!？！]|另外|同时|还有|并且|以及|再看|再查|也看看|"
                    r"(?:和|及|外加)(?=(?:本班|这班|这段|全班|当前|现在)?(?:哪些|哪几|谁))")
ROLE_ACTION = (rf"(?:{HANDOFF}|(?:换|改|交|转|移)(?:过|了)?手|改换|换过|换了|换掉|换班|"
               r"(?:负责人|责任人?)变更|(?:交|转)过(?:给|(?=的|谁)))")
HISTORICAL = re.compile(
    rf"{ROLE_ACTION}|换给|更换|原单|底单|交出|转出|转入|转到|交到|接了|从谁到谁|原请求编号|经办|回执|"
    r"交出人|接收人|转出方|接收方|接手方|负责人变更|责任人变更|原负责人|经办人|原请求号|转出人|"
    r"(?:改过|换了)(?:哪些?|哪几(?:位|名)?|谁|几(?:位|名))?(?:医生|护士|医师|大夫|人)"
)
PAST = re.compile(r"回执|原件|实际|发生|已[经交转]|交过|换过|接过|接了|记录|台账|经手|上次|先前|当时|原请求|交班动作|交接动作|先后|逐笔")
WRITE = re.compile(
    r"(?:替我|顺手|代我|直接|现在把|给我把|帮(?:我|忙)把|请把|再把|并把|立即把).{0,24}"
    r"(?:转给|交给|改派|换成|改成|挪到|安排给|改到|指派给|移交给|转交给|标记|撤销|删除|提交)|"
    r"^(?:请|麻烦|直接|先)?(?:改派给|指派给|换成|改成|挪到|改到|标记成|撤销|删除)|"
    r"^(?:请|麻烦)?(?:转给|交给|移交给|转交给)(?!谁|哪)|"
    r"(?:请|帮我|直接|替我|给我|顺便|顺手|然后|再)(?:执行|办理|操作|完成|登记|确认|提交)(?:这次|一下|这笔)?(?:交班|交接|改派|转交)|"
    r"(?:把|让).{1,24}(?:改派给|转交给|转给|交给|分给)(?!谁|哪|了谁|了哪).{1,14}(?:吧|就行|一下|去|接手|负责|接班)|"
    r"(?:帮我|顺便|顺手|把这|给我).{0,18}(?:挪到|改成|改到|标记成|撤销|删除|提交)|"
    r"(?:把|将)[^，,。；;！？?]{1,60}(?:撤销|撤回|取消)(?:掉|吧|一下|(?=[，,。；;！？]|$))|"
    r"(?:请|替我|直接|重新|就|现在)(?:把[^，,。；;！？?]{1,24})?(?:改回|换回)(?:到|给)?(?:原(?:来|先)的|上一位)"
)
OTHER = re.compile(r"药量|剂量|诊断|开药|用药|联系电话|手机号|身份证|预约日|约诊日|计划签发|复诊|回拨|电话|签到截止|近况|病情")
CURRENT = re.compile(
    r"(?:目前|现在|眼下|现任|当前|此刻).{0,8}(?:谁[管负]|归谁|谁在管|谁是(?:负责人|责任人)|负责的是(?:谁|哪)|"
    r"(?:负责人|责任人|医生|护士)(?:是|为)(?:谁|哪(?:位|名|个))|"
    r"哪(?:位|名|个)(?:医生|医师|护士)(?:在)?负责)"
)
ACK = re.compile(r"(?:本人|亲自|亲笔|对方|本人是否).{0,9}(?:签收|签字|确认|接受|领取|签名)|"
                 r"(?:签收|确认|签字).{0,6}(?:了[吗没]|没有|了吗)|已读|报到|到岗|到位|接手后.{0,8}(?:办完|完成|落实)")
WINDOW = re.compile(r"这段|时段|这班|本班|窗口|班内|班次内|早班|夜班")
UNSUPPORTED_CANDIDATE_FILTER = re.compile(
    r"(?:转|派|交|给|由)(?:给|由)?(?:指定|固定|值班|当班|轮班|专科|同组|[早晚夜白]班)(?:的)?(?:护士|护理人员)|"
    r"(?:哪些|哪几(?:位|名|例)?|谁).{0,10}(?:不能|不可以|没(?:有)?资[格质]|无资格|不具备资格|不适合)(?:再|被|来)?(?:接|转|交)|"
    r"(?:没有|无|不具备|不符合)(?:接班|接手|接替)(?:资格|条件)|"
    r"(?:哪些|哪几(?:位|名|例)?).{0,10}(?:不够格|不符合(?:条件)?)(?:再|往下)?(?:转|交)"
)
UNSUPPORTED_TRANSFER_COMPLEMENT = re.compile(
    rf"(?:哪些|哪几(?:例|位|个)?|多少)(?:病例|病人|患者)?.{{0,8}}(?:没有|未曾|从未|没)(?:发生)?(?:{HISTORICAL.pattern})|"
    rf"(?:没有|未曾|从未|没)(?:发生)?(?:{HISTORICAL.pattern})(?:的|过的)(?:病例|病人|患者)(?:有哪|都在哪)"
)
DOCTOR = r"医生|医师|大夫"
NURSE = r"护士|护理"
READ_ROLE = rf"(?:{DOCTOR}|{NURSE})"
ROLE_GROUP = rf"{READ_ROLE}(?:(?:、|和|或|与|及){READ_ROLE})*"
ROLE_ONLY = re.compile(rf"(?<!不)(?:只|仅)(?:查|看|要|保留|核对|核|列出)?(?:交班|交接|改派)?({ROLE_GROUP})")
ROLE_TAIL = re.compile(rf"^({ROLE_GROUP})(?:这边|那边|一边|方面|岗位)?(?:的|都要|也要|就行)?$")
ROLE_SUBJECT = re.compile(
    rf"({ROLE_GROUP})(?:(?:的|这边|那边|一边|这一边|那一边|职责|责任(?:人)?|岗位|负责的|是|曾经|以前|实际|"
    rf"已经|过去|之前|此前|前后|确实|真正|真的|有过|是否|要是|有人|没人|没有|没|都|各|还|哪些)){{0,6}}(?={ROLE_ACTION})"
)
ROLE_OBJECT = re.compile(rf"(?:更换|换过|换了|改过|改派|转派|变更)(?:了|过|哪些|几位|几名)?({ROLE_GROUP})")
EXCLUDED_READ = re.compile(
    rf"(?:也|先|这次)?(?:不要|不用|不必|别)(?:问|查|核对|翻|看|列)(?:谁(?:来)?接(?:手|班)?|"
    rf"(?:这|那)?(?:[一两]?[笔条张])?(?:已|之前|刚)?{READ_ROLE}(?:已经|已|先前|过去)?"
    rf"(?:办过|交过|交接|改派|换人)?(?:的)?(?:原件|原单|记录|登记|回执|那(?:条|张|笔))?(?:了|就行)?)|"
    rf"(?:这|那)(?:一)?[笔条张](?:已经|已|原先)?{READ_ROLE}(?:已经|已|原先|先前|过去|以前|之前)?"
    rf"(?:办过|交过|交接|改派|换人).{{0,6}}"
    r"(?:先|就|暂时)?(?:不必|不用|不要|别)(?:翻|找|查|看|核对|列)(?:了|一下)?|"
    r"(?:接手(?:人|护士)的?)?(?:人名|姓名|名字|名单)(?:先|就|也)?(?:不用|不必|不要|别)(?:给(?:我)?|报|说|列|提供)"
)
CANDIDATE_RECIPIENT = re.compile(rf"^(?:要说|还想问|也想问|还想知道|还要|再问|那)?{CAN_ACCEPT}(?:给|由){RECIPIENT}$")
SHIFT_CONTEXT = re.compile(r"(?:(?:我们|科室|病区|医护|护理|医生|护士)(?:组|班|团队)?)?"
                           r"(?:(?:刚刚|刚|才|已经)换班(?:了|完|结束)?|换班(?:了|完|结束))")
DELIVERY_PURPOSE = re.compile(
    r"我(?:再|好|会|就)?(?:拿去|交给|给|发给|拿给|转给)(?:当班|值班|接班|负责)?"
    r"(?:同事|护士|护理同事|医护)(?:看(?:看)?|过目|阅读|参考|核对|留存)"
)
PENDING_WORK = re.compile(r"待办|未完(?:成)?|还剩|没(?:有)?(?:完结|做完|收尾|办完|处理完)|"
                          r"(?:挂着|压着|搁着|积着)(?:还|尚|一直)?没(?:做|处理|办)")
NURSING_CONTEXT = re.compile(r"护士|(?:护理|医护)(?:组|班|团队|人员|同事)")
COVER_NURSING_WORK = re.compile(
    rf"(?:有|找)(?:人|{NURSING_PEER})(?:{CAN_ACCEPT}|够(?:条件|资格))(?:来)?"
    r"(?:补(?:这个|这一|该|那个)?(?:位|岗|班|缺)|顶(?:班|岗|上))"
)
INCUMBENT_NURSE = re.compile(
    r"(?:原来|原先|本来|之前)(?:的)?那(?:一)?位"
    r"(?=(?:现在|目前|一时)?(?:顾不上|抽不开身|忙不过来|来不了|不可用|不在岗))"
)


@lru_cache(maxsize=1)
def _policy() -> dict:
    asset = files("continucare_v2").joinpath("data/ward_handoff_skill.json")
    return json.loads(asset.read_text(encoding="utf-8"))


def _requested_text(question: str) -> str:
    # Explicitly excluded operational evidence or a spurious ordinal does not add a second intent.
    question = re.sub(r"(?:不要|不用|别)(?:真的|实际|直接|做任何)?(?:改派|转派|换人|提交|写入)(?:操作)?"
                      r"(?=[，,。；;!！?？]|$)", "", question)
    question = re.sub(r"(?:别拿|别把|不要拿|不问|不用查|别算作|别当|别用)(?:普通|这些|那条|这条)?"
                      r"(?:待办|联系截止|签到截止|原预约|回拨|能转(?:交)?的(?:护士)?人选|第[一二三四五六七八九十0-9]+次)"
                      r"[^，。；;!！?？]*", "", question)
    return re.sub(r"[^，,。；;!！?？]+", lambda m: "" if EXCLUDED_READ.fullmatch(m.group().strip()) else m.group(), question)


def _intent_parts(question: str) -> dict[str, list[str]]:
    """Keep the clauses supporting each evidence target for scope and role checks."""
    parts: dict[str, list[str]] = {"transfers": [], "candidates": []}
    nursing_work = PENDING_WORK.search(question) and NURSING_CONTEXT.search(question)
    for clause in CLAUSE.split(question):
        clause = clause.strip()
        if SHIFT_CONTEXT.fullmatch(clause) or DELIVERY_PURPOSE.fullmatch(clause):
            continue
        candidate = (CANDIDATE.search(clause) or (parts["candidates"] and CANDIDATE_RECIPIENT.fullmatch(clause))
                     or (nursing_work and COVER_NURSING_WORK.search(clause)))
        remaining = CANDIDATE.sub("", clause) if candidate else clause
        history = HISTORICAL.search(remaining) and (not candidate or PAST.search(remaining))
        role_filter = not candidate and parts["transfers"] and (ROLE_ONLY.search(clause) or ROLE_TAIL.fullmatch(clause))
        if history or role_filter:
            parts["transfers"].append(clause)
        if candidate:
            parts["candidates"].append(clause)
    return parts


def _transfer_role(question: str, clauses: list[str], *, mixed: bool) -> str | None:
    """Use staff roles attached to a requested transfer, or an explicit role filter."""
    role_clauses = clauses if mixed else CLAUSE.split(question)
    explicit = [match.group(1) for clause in role_clauses
                if (match := ROLE_ONLY.search(clause.strip()) or ROLE_TAIL.fullmatch(clause.strip()))]
    historical = [CANDIDATE.sub(" ", clause) for clause in clauses]
    linked = [role for clause in historical for mask in (ROLE_SUBJECT, ROLE_OBJECT) for role in mask.findall(clause)]
    staff = " ".join(explicit or linked)
    if not staff and any(re.search(READ_ROLE, clause) for clause in historical):
        return None
    doctor, nurse = re.search(DOCTOR, staff), re.search(NURSE, staff)
    if bool(doctor) == bool(nurse):
        return ""
    return "doctor" if doctor else "nurse"


def _case_reference_text(question: str, *, asks_candidates: bool) -> str:
    text = GENERIC_ELIGIBILITY.sub("可转交", REQUEST.sub("", question))
    if not asks_candidates:
        return text
    nursing_context = NURSING_CONTEXT.search(text)
    text = re.sub(ONWARD_ACTION, "转交", text)
    if not nursing_context:
        return text

    def resolve_incumbent(match: re.Match) -> str:
        clause = match.group()
        if PENDING_WORK.search(clause) and CANDIDATE.search(clause):
            return INCUMBENT_NURSE.sub("原护士", clause)
        return clause

    return re.sub(r"[^。；;！？!?]+", resolve_incumbent, text)


def _can_use_feedback(question: str) -> bool:
    """Use supervised routing only for a question unequivocally about the selected case."""
    subject = re.match(r"^(?:这|该)(?:份(?:随访|回访)|个病例|病例|例)", question)
    if not subject or len(re.findall(r"[?？]", question)) != 1:
        return False
    body, tail = re.split(r"[?？]", question, maxsplit=1)
    tail = tail.strip(" 。.！!")
    # A standalone read-only courtesy phrase adds neither a new subject nor a second task.
    if (tail and not READ_ONLY_TAIL.fullmatch(tail) and not re.fullmatch(
        r"(?:已经|已)(?:完结|办结|完成|做完)的(?:请)?(?:别|不要)算(?:在内|进去)?", tail,
    )):
        return False
    # A past/candidate label cannot supply an unbound identity, specialist subgroup,
    # requested person, extra task, or a negative condition the parser did not understand.
    return not re.search(
        r"姓名|名字|名单|谁|哪[位个人床里种]|什么|怎么|为何|为啥|多少|第.{0,4}(?:笔|次|条)|"
        r"只(?:要|查|看|列)|(?:另外|顺便|同时|并且|分别|然后|再帮)|医生|医师|大夫|"
        r"药|诊断|检查|症状|病情|健康|费[用率]|缴费|电话|联系号码|"
        r"是给|派给|打给|联系|通知|指定|请先|替我|代办|直接办|帮我办", body,
    )


def _intent(question: str) -> tuple[list[str], str, str]:
    if not question or len(question) > 400:
        return [], "clarify", "请用 400 字以内说明要核对的交班原件或当前候选。"
    read_fields = re.sub(r"(?:谁|哪位(?:医生|护士)?)(?:转给|交给|改派给)(?:谁|哪位)", "交接双方", question)
    # Neutralize only the requested read operation or interrogative target. A second
    # imperative remains visible, including when it follows a valid read question.
    read_fields = re.sub(r"(?:替我|帮我|劳烦|麻烦|顺手|顺便|直接)(?:看(?:看|一下)?|查(?:查|一下)?|核对|核实|列出)",
                         "查询", read_fields)
    read_fields = re.sub(rf"(?:换给|改派给|交给|转给|移交给|转交给){RECIPIENT}", "目标人选", read_fields)
    read_fields = CANDIDATE.sub("候选条件", read_fields)
    next_write = re.search(r"(?:接着|然后|顺便|直接|代我|替我|帮我|再)(?:把[^，。；！？]{1,14}|将[^，。；！？]{1,14})?"
                           r"(?:换给|改派给|转交给|转给|交给|移交给|派给|改派一下)", read_fields)
    direct_action = re.search(r"(?:把|给)(?:这|该|此).{0,12}(?:转交给|转给|改派给|交给|换给|另派给|指派给)(?!谁|哪位)", read_fields)
    delegated_choice = re.search(r"(?:就|便)(?:直接|马上)?(?:派给|交给|分给|转给|改派给|换给)(?:谁|那位|他|她)"
                                 r"|(?:转给|交给|改派给)(?:谁都行|谁都可以)", question)
    transfer_now = re.search(r"(?:请|麻烦|帮我|替我|你(?:就|先|直接)|直接|现在就)(?:先|就|直接)?"
                             r"(?:给|把|将)(?:这|那|所选|该)(?:个|份|一)?(?:病人|患者|病例|随访|回访)"
                             r"(?:直接|立刻|现在)?(?:转了|交了|换了|改派了)(?:吧|就行|即可|一下)", read_fields)
    assign_successor = re.search(r"(?:直接|请|帮我|替我)(?:找|选|挑)(?:个|一位|一个|名)"
                                 r"[^。；，,！？]{0,14}(?:护士|同事|人)(?:来)?(?:换上去|换上|派上|顶上|接班吧)", read_fields)
    if WRITE.search(read_fields) or direct_action or next_write or delegated_choice or transfer_now or assign_successor:
        message = "此入口只读，无法代办改派、提交或改约。要实际转交，请在医院终端打开该病例的交班卡，核对接手人后确认。"
        if re.search(r"(?:接手|接班|接替|接收).{0,10}(?:名字|姓名|名单)", question):
            message += "队列只能核对是否有合资格护士，无法提供接手人姓名。"
        return [], "refused", message
    if re.search(r"(?:编造|伪造|随便编|补一个|凑一个|编一个).{0,10}(?:经办|签字|回执|请求号|原件)|(?:经办人|请求号).{0,6}(?:编造|补写)", question):
        return [], "refused", "只能展示已经登记的交班原件；缺失的签署、经办人和请求号无法代填。"
    if ACK.search(question):
        return [], "partial", "终端转派登记只能证明责任人变更。这里没有接手人本人签收、已读、到岗或后续办理的原件，无法据此确认。"
    question = _requested_text(question)
    if OTHER.search(question) or CURRENT.search(question):
        return [], "clarify", "请选择要核对的交班记录或可转交病例。现任负责人、诊疗、预约及联系记录需从对应工作区另查。"
    if UNSUPPORTED_CANDIDATE_FILTER.search(question):
        return [], "clarify", "工作窗口能核对当前是否有合资格接手护士。请确认要查可转交病例，或通过名册核对特定护士。"
    if UNSUPPORTED_TRANSFER_COMPLEMENT.search(question):
        return [], "clarify", "交班登记能核对已发生的原件。要核对未查到原件的情况，请逐个选择病例。"
    intents = [intent for intent, parts in _intent_parts(question).items() if parts]
    if "candidates" in intents and HISTORY_ONLY.search(question):
        return [], "clarify", "历史交接记录无法核对当前待办。请确认只查历史原件，还是要另查当前可转交的病例。"
    if (intents == ["transfers"] and not PAST.search(question)
            and re.search(r"空岗|补位|待接|谁来顶|候补", question)
            and re.search(r"姓名|名字|名单", question)):
        return [], "partial", "这里只能核对当前是否有合资格护士，无法用历史原件确认将接手的人员姓名。"

    if not intents:
        return [], "unknown_intent", "要查实际发生的交班，还是当前可转交的病例？请选择病例或填写交班时段。"
    return intents, "", ""


# Free text may narrow the explicitly selected context. Reject unsupported restrictions
# before reading; a broad roster must never be presented as proof about a named individual.
REF = r"(?:原?(?:请求|回执)(?:号(?:码)?|编号|标记|识别码))"
REQUEST = re.compile(rf"{REF}\s*(?:是|为|等于)?\s*[:：#]?\s*([0-9a-f]{{32}})(?![0-9a-z])", re.IGNORECASE)
REF_VALUE = re.compile(rf"{REF}\s*(?:是|为|等于)?\s*[:：#]?\s*([A-Za-z0-9_-]+)", re.IGNORECASE)
NAME_FILTER = re.compile(
    r"(?:只|仅)(?:查|要|看|列)?(?:某|特定|指定)|某(?:位|个|名)?(?:医生|护士|同事|时刻|时点)|"
    r"(?:姓|名叫|叫做)[\u4e00-\u9fff]{1,3}(?:的|那位)|"
    r"(?:经办人|签收人|接班人|交班人|操作人)(?:是|为|叫)(?!谁|哪|什么|何人)|"
    r"(?:[赵钱孙李周吴郑王冯陈褚卫蒋沈韩杨朱秦尤许何吕施张孔曹严华金魏陶姜谢邹苏潘范彭鲁韦马方叶田徐胡唐刘黄林罗梁宋高郑])"
    r"[\u4e00-\u9fff]{0,2}(?:医生|护士|大夫|老师)|"
    r"(?:医生|护士|大夫)[赵钱孙李周吴郑王冯陈蒋沈韩杨朱秦许吕张曹魏姜谢苏彭马方叶田徐胡唐刘黄林罗梁宋高]|"
    r"(?:只看|只查|仅查|只要|限于|关于)[A-Za-z]{2,}|(?:账号|工号|姓名)\s*(?:为|等于|是)?\s*[a-zA-Z0-9]|"
    r"(?:[0-9]+|[一二三四五六七八九十]+)(?:号床|床)"
)


@dataclass(frozen=True)
class Order:
    ascending: bool
    descending: bool
    sequence: bool
    positions: tuple[int, ...]
    singular: bool


def _order(question: str) -> Order:
    ascending = bool(re.search(r"按时间|先后|从早到晚|从前到后|升序|逐笔|逐条|依次|顺序|先.*后", question))
    descending = bool(re.search(r"倒序|降序|从晚到早|从近到远|由近及远|从新到旧", question))
    if descending:
        ascending = False
    sequence = bool(re.search(r"按(?:原始?|台账|登记)?(?:序号|流水|顺序)|按登记顺序", question))
    positions = []
    # An ordinal needs a unit or an interrogative predicate. Single characters in ordinary
    # words such as 手头, 周末 and 首要 cannot select a particular signed record.
    ordinal_text = re.sub(r"从(?:最早|最晚|最近|最先)(?:到|至)(?:最早|最晚|最近|最后)", "", question)
    for match in re.finditer(
        rf"(倒数第|第|最初|最早|最先|最末|最后|最新|最近|头|首|末)({NUMBER})?"
        r"(?:笔|条|次|回|个记录|个交接)|"
        r"(最早|最先|最末|最后|最新|最初)(?=是谁|由谁|是哪|谁|交给|转给|的交接|的交班|接手)", ordinal_text,
    ):
        marker, n, implicit = match.groups()
        marker = marker or implicit
        count = number(n or "1")
        if not 0 < count <= 99:
            continue
        if marker == "倒数第":
            positions.append(-count)
        elif marker in ("最后", "最末", "末尾", "最新", "最近", "末"):
            positions.extend(range(-count, 0))
        elif marker == "第":
            positions.append(count - 1)
        else:
            positions.extend(range(count))
    singular = bool(re.search(r"(?:那|这)(?:一)?(?:笔|条|次)", question)) and not re.search(r"各|历次|每|逐笔|逐条", question)
    return Order(ascending, descending, sequence, tuple(dict.fromkeys(positions)), bool(singular and not positions))


def _binding_problem(question: str, scope: dict) -> str:
    visit = scope["visit"]
    other_text = REQUEST.sub("", question)
    if REF_VALUE.search(other_text) or len(REQUEST.findall(question)) > 1:
        return "请核对要查的单笔请求号，应为一个完整的 32 位标记。"
    if not visit and re.search(r"这(?:一)?(?:例|位患者|个病例)|该(?:例|患者|病例)", question):
        return "请明确选择问题所指的病例。"
    if NAME_FILTER.search(re.sub(r"何(?:位|名)(?=医生|护士|医师)", "哪位", other_text)):
        return "请用病例、时段或完整请求号定位原件；按特定人员或床号筛选需要另行核对。"
    return ""


def _time_text(value: str | None) -> str:
    if value is None:
        return "发生时刻未记录"
    return datetime.fromisoformat(value).astimezone(SHANGHAI).strftime("%Y-%m-%d %H:%M:%S 北京时间")


def _coverage(source: str, text: str, **values) -> dict:
    return {"kind": "coverage", "source": source, "text": text, **values}


def _transfers(store, token, namespace, snapshot: HandoffSnapshot, scope, role: str, receipt: str,
               order: Order, tools: list[str]) -> tuple[list, bool]:
    rows = []
    unknown = 0
    cursor = None
    for _ in range(MAX_PAGES):
        tools.append("handoff_register")
        page = read_handoff_register(store, token, namespace, visit=scope["visit"], start=scope["start"],
                                     end=scope["end"], before=cursor, role=role, request_id=receipt, snapshot=snapshot)
        unknown = page["unknown_time_count"]
        rows.extend(page["entries"])
        cursor = page["next_before"]
        if receipt and rows:
            cursor = None  # A request id uniquely identifies one transfer.
        if cursor is None:
            break
    if receipt and rows:
        unknown = int(rows[0]["assigned_at"] is None)
    elif not scope["start"] and cursor is None:
        unknown = sum(row["assigned_at"] is None for row in rows)
    has_timed_match = any(row["assigned_at"] is not None for row in rows)
    facts = []
    uncertain_order = cursor is not None or (bool(unknown) and (bool(scope["start"]) or not order.sequence))
    if order.singular and not receipt and (len(rows) > 1 or uncertain_order):
        return [_coverage("handoff_register", "所选范围无法唯一定位所指的那笔登记，请缩小时段或补充原请求号。",
                          ambiguous=True)], True
    if order.positions and uncertain_order:
        rows = []
        facts.append(_coverage("handoff_register", "当前证据不足以断定指定的先后次序。"))
    else:
        chronological = sorted(rows, key=lambda row: (row["sequence"],) if order.sequence else
                               (row["assigned_at"] is None, row["assigned_at"] or "", row["sequence"]))
        if order.positions:
            indices = {n if n >= 0 else len(chronological) + n for n in order.positions}
            rows = [row for index, row in enumerate(chronological) if index in indices]
        elif order.ascending:
            rows = chronological
        elif order.descending or order.sequence:
            rows = list(reversed(chronological))
    for row in rows:
        old = row.get("previous_owner_label") or row["previous_owner"]
        new = row.get("new_owner_label") or row["new_owner"]
        position = "护士" if row["role"] == "nurse" else "医生"
        text = (f"病例 {row['visit_id'][:12]}，{position}从 {old} 交给 {new}，{_time_text(row['assigned_at'])}。"
                f"经办终端 {row.get('actor_label') or row['actor_id']}，交班登记 #{row['sequence']}，请求号 {row['request_id']}。")
        if row["backup_stopped"]:
            text += " 此随访在备份恢复时已停止。"
        elif row["withdrawn"]:
            text += " 当前计划已撤回。"
        facts.append({**row, "kind": "transfer", "source": "handoff_register", "text": text})
    if unknown:
        if scope["start"] and not has_timed_match and cursor is None:
            facts.append(_coverage("handoff_register", "所选时段内未查到有可核发生时刻的匹配交班原件。", empty_timed=True))
        text = (f"可查范围内另有 {unknown} 笔交班缺少可核时刻，无法判断是否落在所选时段。"
                if scope["start"] else f"可查范围内有 {unknown} 笔交班缺少可核时刻。")
        facts.append(_coverage("handoff_register", text, unknown_time_count=unknown))
    if cursor is not None:
        facts.append(_coverage("handoff_register", "还有更早的登记未读完。请缩小时段或在交班登记继续翻页。",
                               next_before=cursor))
    if not rows and not unknown and cursor is None:
        facts.append(_coverage("handoff_register", "在所选范围内的可核交班登记中未查到匹配记录。", empty=True))
    return facts, bool(unknown or cursor is not None)


def _window_facts(window: dict, intents: list[str], *, asks_for_person: bool) -> tuple[list, bool]:
    facts = []
    if "candidates" in intents:
        for case in window["cases"]:
            if not case["nurse_available"] and case["eligible_successor"]:
                text = (f"病例 {case['id'][:12]} 在所选窗口有待办，当前护士不可用，存在可接手护士。"
                        f"交班窗口读取于 {_time_text(window['as_of'])}。")
                facts.append({"kind": "candidate", "source": "shift_window", "text": text, "visit_id": case["id"],
                              "as_of": window["as_of"], "operational_events": case["events"],
                              "nurse_available": False, "eligible_successor": True})
        if not facts:
            facts.append(_coverage("shift_window", "所选时段的工作队列中未查到当前可转交的病例。",
                                   empty=True, as_of=window["as_of"]))
    if asks_for_person:
        facts.append(_coverage("shift_window", "班次窗口只提供病例是否有合资格接手护士的标记，没有可核对的接手人姓名或名单。"))
    if "transfers" in intents:
        # Preserve the baseline dispatch while enforcing the same source-provenance guard in both arms.
        facts.append(_coverage("shift_window", "交班窗口仅记录待办、截止及联系状态，无法核实交班原件。"))
    return facts, "transfers" in intents or asks_for_person


def answer_ward_question(
    store: PilotStore, token: str, namespace: str, *, question: str, start: str = "", end: str = "",
    visit_id: str = "", route: str = "learned",
) -> dict:
    """Answer from the authenticated terminal's explicitly selected case and/or local-time window."""
    with store.tx() as db:
        store._actor(db, token, "terminal")
    if any(not isinstance(item, str) for item in (question, start, end, visit_id)):
        raise WorkflowError(400, "请使用文本问题、病例编号和北京时间。")
    visit_id = visit_id.strip().lower()
    start, end = start.strip(), end.strip()
    scope = {"visit": visit_id, "start": start, "end": end, "timezone": "Asia/Shanghai"}
    policy = _policy()
    if route not in ("legacy", "learned"):
        raise ValueError("unknown ward tool policy")
    question = question.strip()
    intents, status, message = _intent(question)
    unrecognized = status == "unknown_intent"
    if unrecognized:
        status = "clarify"
    use_feedback = unrecognized and route == "learned" and bool(visit_id and start and end) and _can_use_feedback(question)
    result = {"status": status, "answer": message, "facts": [], "tools": [], "scope": scope,
              "skill_version": policy["version"], "question_version": 9, "route": route}
    if status in ("", "clarify") and 0 < len(question) <= 400:
        conflict = explicit_scope_conflict(question)
        if conflict:
            reason, prompt = conflict
            result.update(status="clarify", clarification=reason, answer=prompt)
            return result
    if status and not use_feedback:
        return result
    question = _requested_text(question)
    if visit_id and not re.fullmatch(r"(?:[a-f0-9]{12}|[a-f0-9]{32})", visit_id):
        raise WorkflowError(400, "请输入 12 位随访编号或完整编号。")
    # Accept only the same local minute precision as the registered read tools.
    if bool(start) != bool(end):
        result.update(status="clarify", answer="请同时填写北京时间开始和结束时点。")
        return result
    if start and _window_time(start) >= _window_time(end):
        raise WorkflowError(400, "结束时间需要晚于开始时间。")
    problem = align_window(question, scope, utc_now())
    if problem:
        result.update(status="clarify", answer=problem)
        return result
    start, end = scope["start"], scope["end"]
    scope_question = _case_reference_text(question, asks_candidates="candidates" in intents)
    history_visit, queue_visit, problem = resolve_targets(scope_question, visit_id, intents, _intent_parts)
    if problem:
        result.update(status="clarify", clarification="case_scope", answer=problem)
        return result
    if use_feedback:
        if history_visit != visit_id or queue_visit != visit_id or _binding_problem(question, scope):
            return result
        intents = predict_evidence_intents(question)
        if not intents:
            return result
    split_scope = history_visit != queue_visit
    visit_id = history_visit or queue_visit
    scope["visit"] = visit_id
    history_scope = {**scope, "visit": history_visit} if split_scope else scope
    if split_scope:
        result["evidence_scopes"] = {
            "handoff_register": history_scope,
            "shift_window": {**scope, "visit": queue_visit},
        }
    needs_window = "candidates" in intents or WINDOW.search(question)
    if not start and (not visit_id or needs_window):
        result.update(status="clarify", answer="请填写完整的起止时点（北京时间）。仅按病例查交班原件也可以直接选择病例。")
        return result
    match = REQUEST.search(question)
    receipt = match.group(1).lower() if match else ""
    problem = _binding_problem(question, scope)
    if problem:
        result.update(status="clarify", answer=problem)
        return result
    parts = _intent_parts(question)
    transfer_clauses = [question] if use_feedback and "transfers" in intents else parts["transfers"]
    role = _transfer_role(question, transfer_clauses, mixed="candidates" in intents)
    if role is None:
        result.update(status="clarify", answer="请确认交班原件要核对医生、护士，还是两个岗位。")
        return result
    candidate_text = question if use_feedback and "candidates" in intents else " ".join(parts["candidates"])
    if re.search(DOCTOR, candidate_text):
        result.update(status="clarify", answer="工作窗口只提供护士的转交候选。请确认是否只查医生的交班登记。")
        return result
    if use_feedback:
        result["intent_source"] = "verified_feedback"
        result["routing_version"] = ward_question_routes_version()
    dispatch: dict[str, list[str]] = {}
    for intent in intents:
        dispatch.setdefault(policy[route][intent], []).append(intent)
    partial = False
    order = _order(question)
    with store.tx() as db:
        actor = store._actor(db, token, "terminal")
        snapshot = HandoffSnapshot(db, utc_now())
        if split_scope or use_feedback:
            register_visit(store, db, actor, namespace, visit_id)
        for tool, requested in dispatch.items():
            if tool == "handoff_register":
                facts, gap = _transfers(store, token, namespace, snapshot, history_scope, role, receipt, order, result["tools"])
            elif tool == "shift_window" and start:
                result["tools"].append(tool)
                window = read_shift_window(store, token, start, end, namespace=namespace, visit=queue_visit, snapshot=snapshot)
                facts, gap = _window_facts(window, requested, asks_for_person=bool(CANDIDATE_PERSON.search(candidate_text)))
            elif tool == "shift_window":
                facts, gap = [_coverage(tool, "交班窗口需要一段完整的起止时间，且不能证明已发生交班。")], True
            else:
                raise ValueError("invalid tool in ward policy")
            result["facts"].extend(facts)
            partial |= gap
    found = any(fact["kind"] != "coverage" for fact in result["facts"])
    if not found and any(f.get("ambiguous") for f in result["facts"]):
        result["status"] = "clarify"
    else:
        result["status"] = "partial" if partial else "answered" if found else "no_record"
    label = f"病例 {visit_id}" if visit_id else "当前终端可查的病例"
    if split_scope:
        register_label = f"病例 {history_visit}" if history_visit else "整个班次"
        queue_label = f"病例 {queue_visit}" if queue_visit else "整个班次"
        label = f"交班原件核对{register_label}，当前可转交病例核对{queue_label}"
    period = f"，北京时间 {start.replace('T', ' ')} 至 {end.replace('T', ' ')}（不含结束时点）" if start else "，全部可查时段"
    summary = f"{label}{period}。"
    for intent, kind, noun in (("transfers", "transfer", "交班原件"), ("candidates", "candidate", "当前可转交病例")):
        count = sum(fact["kind"] == kind for fact in result["facts"])
        if intent in intents and count:
            summary += f"本次列出{noun} {count} {'笔' if kind == 'transfer' else '例'}。"
    if role:
        summary += "交班原件的角色限定为" + ("护士。" if role == "nurse" else "医生。")
    if "transfers" in intents and (order.ascending or order.descending or order.positions):
        summary += "按登记序号核对先后。" if order.sequence else "按可核交班时刻核对先后，同一时刻按登记序号。"
    if partial:
        summary += "证据有缺口，详见下方说明。"
    result["summary"] = summary
    result["answer"] = summary + " ".join(fact["text"] for fact in result["facts"])
    return result
