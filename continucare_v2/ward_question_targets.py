"""Bind a case and a ward-wide request separately when the speaker explicitly asks for both."""

import re
from collections.abc import Callable

from .ward_question_scope import CASE_NUMBER, DEICTIC, resolve_case

WARD = re.compile(r"全班|整班|整个班次|全病区|整个病区|全院|全部病例|所有病例|全部患者|所有患者")
# A comma may also connect an availability condition to its consequence inside a single request.
# Only consider it as a boundary when the following text introduces a separate scope.
BOUNDARY = re.compile(r"[。；;？！?!]|顺便|同时|另外|再看看?|另查|再查|并且|"
                      r"[，,](?=(?:请|把|想看|核对|查|看)?(?:全班|整班|整个|全病区|全院|所选|这例|这个病例))")
NEGATED_SCOPE = re.compile(r"不用|不看|别查|别看|不要|排除|除了?|跳过|不含|只限|并非|不是|不算|不包括")


BED_LOCATION = re.compile(r"(?:靠|临|挨|贴|对)(?:着|近)?(?:窗|门|墙|走廊)(?:边|口|旁|侧)?"
                          r"[^，。？！；,;!?]{0,8}(?:床|病人|患者)|(?:按|凭)(?:这个|那个|病床)?位置(?:找|查|翻)")
SHIFT_NAME = r"(?:白班|夜班|早班|晚班|中班|(?:前|后|上|下)(?:一|个)?班|这(?:个)?班)"


def explicit_scope_conflict(question: str) -> tuple[str, str] | None:
    uncertain = r"(?:记不清|不记得|忘了|想不起|说不准|不确定)(?:楚)?(?:是)?哪(?:一|个|张)?"
    if re.search(uncertain + "床", question) and re.search(uncertain + "班", question):
        return "case_scope", "请先选择病例或填写随访编号，并确认班次的北京时间起止，再查原件。"
    if BED_LOCATION.search(question):
        return "case_scope", "床位位置无法核对病例。请填写随访编号或在终端选择病例，再按所选编号提问。"
    if re.search(rf"{SHIFT_NAME}\s*(?:还是|或者|或是|或)\s*{SHIFT_NAME}", question):
        return "shift_scope", "问题给出了两个可能的班次。请确认一个班次并填写对应的北京时间起止，再查交班。"
    return None


def resolve_targets(question: str, selected: str, intents: list[str],
                    classify: Callable[[str], dict[str, list[str]]]) -> tuple[str, str, str]:
    """Return register visit, queue visit, and a clarification if either scope is unverified."""
    binds_case = bool(DEICTIC.search(question) or CASE_NUMBER.search(question))
    ward = WARD.search(question)
    if selected and ward and not binds_case:
        return selected, selected, "问题提到整个班次，界面还选有单个病例。请核对病例和班次范围。"
    if len(intents) != 2 or not ward or not (selected or binds_case):
        visit, problem = resolve_case(question, selected)
        return visit, visit, problem

    message = "请分别说明哪一项只查所选病例、哪一项查整个班次，再核对交班原件和可转交病例。"
    if not binds_case or NEGATED_SCOPE.search(question):
        return selected, selected, message

    for boundary in BOUNDARY.finditer(question):
        left, right = question[:boundary.start()], question[boundary.end():]
        if bool(WARD.search(left)) == bool(WARD.search(right)):
            continue
        broad, narrow = (left, right) if WARD.search(left) else (right, left)
        if DEICTIC.search(broad) or CASE_NUMBER.search(broad):
            continue
        # Broaden only when each clause asks for one distinct source, with an explicit
        # case on one side. Both complete clauses must pass the ordinary identity guards.
        if not (DEICTIC.search(narrow) or CASE_NUMBER.search(narrow)):
            continue
        wide_intents = {kind for kind, clauses in classify(broad).items() if clauses}
        case_intents = {kind for kind, clauses in classify(narrow).items() if clauses}
        if len(wide_intents) != 1 or len(case_intents) != 1 or wide_intents == case_intents:
            continue
        visit, problem = resolve_case(narrow, selected)
        if problem or not visit:
            return selected, selected, problem or message
        wide_visit, problem = resolve_case(broad, "")
        if problem or wide_visit:
            return selected, selected, problem or message
        return (visit, "", "") if "transfers" in case_intents else ("", visit, "")
    return selected, selected, message
