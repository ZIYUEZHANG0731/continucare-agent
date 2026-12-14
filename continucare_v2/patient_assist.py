"""Patient-facing responses grounded in the current plan or public education."""

import re
from datetime import date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from .knowledge import RELEASE, compact

SYMPTOM = re.compile(r"伤口|切口|发烧|发热|体温|红肿|渗液|流脓|呕吐|恶心|腹泻|头晕|头疼|疼痛|咳嗽|乏力|不舒服|不适|过敏")
WOUND = re.compile(r"伤口|切口")
WOUND_CARD = "wound-observation-recording"
WOUND_RECORD = re.compile(
    r"(?:(?:术后|出院后|手术后)的?)?(?:手术)?(?:切口|伤口)的?(?:观察|变化|情况)?"
    r"(?:应该|要)?(?:怎么|怎样|如何)(?:记(?:录)?|登记|描述(?:给护士)?|写给护士|告诉护士)"
)
TEMPERATURE_RECORD = re.compile(
    r"(?:(?:在家|家里|居家|家庭)?(?:测|量)?(?:过的|好的|的)?"
    r"(?:体温|耳温|额温|腋温|口温|肛温)(?:读数|数值)?(?:要|应该|该)?"
    r"(?:怎么|怎样|如何)(?:记(?:录)?|写|登记)(?:给(?:护士|医生)|到(?:居家记录|近况))?"
    r"|(?:在家|家里|居家)用体温计(?:测|量)完(?:了)?(?:随访)?(?:要|需要)?记下什么)"
)
OXYGEN_MEASUREMENT = re.compile(r"血氧|指氧|指脉氧|脉氧仪|spo2|吸氧|用氧|制氧机|氧气机|氧流量")
OXYGEN_CURRENT_SYMPTOM = re.compile(
    r"越来越喘|喘(?:得)?更厉害|(?:越来越|明显)气短|气短.{0,4}加重|呼吸.{0,4}(?:吃力|费劲)|"
    r"(?:今天|刚才|现在|这会儿|刚刚).{0,12}(?:比(?:平时|昨天)喘|更喘|有点喘|有些喘|喘起来|气短|喘憋)"
)
OXYGEN_ASSESSMENT = re.compile(
    r"怎么办|偏高吗|偏低吗|偏不偏低|正常吗|算不算正常|行不行|能不能等|要紧吗|危险吗|"
    r"(?:要不要|需不需要|可以|得不|用不用).{0,6}(?:吸氧|加氧|补氧|就医|去医院)|"
    r"(?:吸氧|用氧|制氧机|氧气机|氧流量).{0,8}(?:调|开大|关小|开到|加到|改到|减少|多少|几档)|"
    r"(?:测|量)(?:几次|几回)|多久测|怎么测|"
    r"(?:比|较).{0,8}(?:低了|降了|掉了|少了)|(?:掉|降)(?:了)?很多|"
    r"(?:报警|警报).{0,12}(?:阈值|设(?:成|为)?多少|低到多少|高到多少)"
)
OXYGEN_OTHER_MEASUREMENT = re.compile(r"手环|腕表|手表|血气|pao2|sao2|脉搏数|脉率|心率|(?<![a-z])(?:pr|pi)(?![a-z])")
# The released source explains the PR label, separately from an oxygen value.
OXYGEN_PR_LABEL = re.compile(r"(?:那栏|一栏|屏幕上|显示的|标着|标的|字母)(?:的)?pr.{0,18}(?:意思|代表|指什么|写成什么)")
OXYGEN_REFERENCE = re.compile(r"^(?:那|所以)?(?:这个(?:数值?|读数|百分比)|这项)|(?:报警|警报).{0,12}(?:设|阈值|多少)")
WOUND_WHEN = re.compile(
    r"昨晚|今早|(?:今天|昨天|前天)(?:早上|上午|中午|下午|晚上)|"
    r"(?:凌晨|清晨|早上|上午|中午|下午|晚上)[零一二两三四五六七八九十\d]{1,3}点|\d{1,2}[:：]\d{2}"
)
PREPARATION_MATERIAL = re.compile(r"(?:照片|图片|报告|资料|材料).{0,12}(?:要带|需要带|带去|带上|该带)")
OBSERVED_CHANGE = re.compile(r"昨晚|从昨天|出现|开始|发红|更红|变红|加重|越来越|持续")
NEXT = re.compile(r"今天.{0,6}(?:做|准备)|下一步|回家.{0,8}先|从哪里开始")
MY_NEXT_ACTION = re.compile(
    r"(?:请问|那|所以)?(?:我)?(?:今天|今日|今儿|现在|接下来|出院后|回家后)?(?:我)?"
    r"(?:还有哪些事|还有什么没做(?:的)?|还有(?:什么|啥)(?:事)?(?:要|需要)做|"
    r"(?:应该|要|得|是要|该|需要|还要|还需要)?(?:先)?(?:做(?:什么|些(?:什么|啥)|啥)|干什么|干嘛)|"
    r"下一步(?:怎么做|做什么|做啥)?|从哪(?:里|儿)开始)(?:呢|呀|啊)?"
)
CALLBACK_SUBJECT = re.compile(
    r"回拨|回访电话|电话回访|护士(?:的)?电话|护士来电|随访来电|给我(?:再)?(?:打|回)(?:个)?电话"
    r"|(?:护士|随访人员).{0,12}(?:打电话|回访)|(?:几点|什么时候|啥时候|何时)(?:再)?回访|回访(?:时间|改到)"
)
CALLBACK_READ = re.compile(r"什么时候|啥时候|几点|何时|哪天|多久|下次|下一次|今天|明天|昨晚|错过|没接|漏接|还有|打过|了吗|时间")
CALLBACK_CHANGE = re.compile(r"改期|改时间|改到|能改|能否换|能不能换|取消|没空接|不方便接|改约|延期|延后")
MEDICATION_LABEL = r"(?:用药(?:单|安排|说明|指导)|处方|药(?:袋|盒|单|品|物)?)"
MEDICATION_DIFFICULTY = (
    r"(?:没(?:有)?(?:配齐|拿全|领全)|领不到|买不到|买不全|看不清|看不懂|认不准|对不上|弄混|找不到"
    r"|没法按[^，。！？]{0,10}(?:执行|做))"
)
MEDICATION_BARRIER = re.compile(
    rf"没有药了|药快吃完|漏服|吃错|停药|换药|加药"
    rf"|{MEDICATION_LABEL}[^，。！？\n]{{0,12}}{MEDICATION_DIFFICULTY}"
    rf"|{MEDICATION_DIFFICULTY}[^，。！？\n]{{0,8}}{MEDICATION_LABEL}"
)
BARRIERS = (
    (re.compile(r"改期|赶不上|来不了|没车|交通|不能去|没人陪|没人送"),
     "可以请随访人员核对可选日期或就诊方式。留言时可以写下你哪几天方便到医院。"),
    (re.compile(r"找不到|忘带|缺少.{0,5}(?:材料|报告|证明)|补办|拿不到.{0,6}(?:报告|小结)"),
     "列一下缺哪份资料、是哪次就诊开的，方便随访人员确认从哪里补取，或是否需要另作安排。"),
    (re.compile(r"领不到|买不到"),
     "可以写下暂时拿不到的是哪一样，请随访人员核对。"),
    (re.compile(r"量不了|没有.{0,6}(?:温度计|血压计)|设备坏了|不会用.{0,5}(?:仪|计)"),
     "可以请随访人员核对是否需要测量，以及能否去附近的机构测量。告诉对方缺的设备或遇到的问题。"),
)

REPORT_CALENDAR_DAY = re.compile(r"(?:[0-9]{4}年)?[0-9]{1,2}月[0-9]{1,2}[日号]|[0-9]{4}-[0-9]{2}-[0-9]{2}")
REPORT_WEEK_DAY = re.compile(r"(上|本|这)(?:周|星期|礼拜)([一二三四五六日天])")
REPORT_DAYS_AGO = re.compile(r"(?<![0-9])([0-9]+|[一二两三四五六七八九十])天前")
REPORT_EXPLICIT_DAY = (
    f"{REPORT_CALENDAR_DAY.pattern}|{REPORT_WEEK_DAY.pattern}|{REPORT_DAYS_AGO.pattern}|今天|昨天|前天"
)
CALLBACK_HISTORY_HOURS = {
    "day": (0, 24), "overnight": (0, 6), "morning": (6, 12), "afternoon": (12, 18), "evening": (18, 24),
}
CALLBACK_DAYPARTS = {"凌晨": "overnight", "早上": "morning", "上午": "morning", "下午": "afternoon", "晚上": "evening"}
CALLBACK_SHORTCUTS = {"昨晚": ("昨天", "evening"), "今早": ("今天", "morning"), "今晚": ("今天", "evening")}
CALLBACK_HISTORY_SCOPE = re.compile(
    rf"{REPORT_EXPLICIT_DAY}|今日|昨日|今儿|明天|后天|{'|'.join(CALLBACK_SHORTCUTS)}|"
    rf"{'|'.join(CALLBACK_DAYPARTS)}|中午|傍晚|半夜|夜里|[0-9]{{1,2}}[:：][0-9]{{2}}|[0-9零一二两三四五六七八九十]{{1,3}}点"
)
CALLBACK_HISTORY_RESULT = re.compile(
    r"(?:电话|回访|回拨|护士|随访人员).{0,22}(?:结果|登记|打过|打了|来电|联系过|有没有打|接通了|没接到)"
    r"|(?:打过|打了|漏接|没接到).{0,8}(?:电话|回访|回拨)"
    r"|(?:回访|回拨)了(?:吗|没)"
)
CALLBACK_HISTORY_FOLLOWUP = re.compile(
    rf"(?P<reference>那天(?:{'|'.join(CALLBACK_DAYPARTS)})?|那晚|那一通|那通|那次)?"
    r"(?:护士|随访人员)?(?:后来|之后|随后)?"
    r"(?:有(?:没有)?)?(?:接通|打通|联系上)(?:的?记录)?(?:了)?(?:吗|没有|没)?[？?。]*"
)
SCHEDULED_CHECKIN_DAY = f"(?:{REPORT_EXPLICIT_DAY}|今日|昨日|今儿|明天|后天)"
SCHEDULED_CHECKIN_QUESTION = re.compile(
    rf"(?:请问|帮我查(?:一下)?|我想知道)?(?:我)?(?P<first>{SCHEDULED_CHECKIN_DAY})"
    rf"(?:(?:和|跟|还有|、|及|[，,])(?P<second>{SCHEDULED_CHECKIN_DAY}))?[，,]?(?:我)?"
    r"(?:(?:是不是|是否|有没有)(?:都)?|(?:都)?)(?:按(?:出院)?计划)?"
    r"(?:没(?:有)?)?(?:完成(?:了)?)?(?:随访)?签到(?:了|过)?(?:吗|没有|没|呢)[？?。]*"
)
REPORT_TOPIC = re.compile(
    r"近况|随访签到|签到记录|(?:上次|上一次|刚才|刚刚|"
    + REPORT_EXPLICIT_DAY + r").{0,4}(?:报了|填了|提交了|报的)(?:什么|啥|哪些)"
)
REPORT_DATE_QUESTION = re.compile(
    REPORT_EXPLICIT_DAY
    + r"|明天|后天|前几天|前两天|上周|上星期|上礼拜|上个月|[0-9]{1,2}(?:月|号)|(?:周|星期|礼拜)[一二三四五六日天]"
)
CURRENT_CARE_QUESTION = re.compile(
    r"怎么办|吃什么药|用什么药|怎么用药|能不能(?:吃|停|少吃)|(?:需要|要不要)(?:去|就医)|还在.{0,10}吗"
)
REPORT_HISTORY_MARKER = re.compile(r"上次|上一次|上一条|最近一次|最近一条|刚才|刚刚|提交|保存|已报|报过|已填|记录|之前|看一下|查看")
REPORT_HANDLING_MARKER = re.compile(r"收到|接到|回复|回信|回了吗|看了没|看了吗|看过|核对|跟进|转给|转交")
REPORT_UNSENT = re.compile(r"(?:没|尚未|还未)(?:有)?(?:提交|保存|发出)|未提交|没点提交|近况草稿")
REPORT_SUBMITTED = re.compile(r"已提交|提交的|提交了(?!吗|没)|已保存|保存的|保存了(?!吗|没)|已报|报了(?!吗|没)|报的|已填")
REPORT_LOOKUP = re.compile(
    r"什么|啥|哪些|哪条|哪次|内容|原话|看一下|查看|有没有|了吗|了没|没收到|收到没有|是否|回复吗|看过吗|有回复|有回信|提交成功|几点|何时"
)
REPORT_CURRENT = re.compile(r"这条|这一条|那条|那一条")
REPORT_FOCUS_REFERENCE = re.compile(r"(?:这条|这一条|那条|那一条)(?:近况|签到记录)")
REPORT_CONTENT = re.compile(r"什么|啥|哪些|内容|原话|查看|看一下")
REPORT_STATUS_QUESTION = re.compile(
    r"^(?:请问|那|然后|现在|后来)?\s*(?:医生|护士|医护|随访团队|随访人员|医院)"
    r"(?:\s|已经|有|给我|给我回|发|的回复|还|收到|接到|看|查|核对|回复|回信|回应|回|看见|看到|反馈|了|过|没|没有|吗|呢|什么时候|何时|几点|的){1,12}[?？。！!]*$"
)


def report_question(text: str, *, continuing: bool = False) -> str:
    text = text.strip()
    if REPORT_TOPIC.search(text) and REPORT_LOOKUP.search(text):
        if (describes_symptom(text) or barrier_question(text)) and CURRENT_CARE_QUESTION.search(text):
            return ""
        if REPORT_UNSENT.search(text):
            return "draft"
        if not (REPORT_HISTORY_MARKER.search(text) or REPORT_HANDLING_MARKER.search(text) or REPORT_SUBMITTED.search(text)):
            return ""
        if REPORT_DATE_QUESTION.search(text):
            return "dated"
        if REPORT_CURRENT.search(text):
            return "current" if continuing else "clarify"
        return "latest"
    if REPORT_STATUS_QUESTION.fullmatch(text):
        return "current" if continuing else "clarify"
    return ""


def submitted_report_day(text: str, today: date) -> date | None:
    days = {match[0] for match in REPORT_DATE_QUESTION.finditer(text)}
    if len(days) != 1 or REPORT_UNSENT.search(text) or not REPORT_SUBMITTED.search(text):
        return None
    return _report_day(days.pop(), today)


def scheduled_checkin_question(text: str) -> tuple[str, ...]:
    match = SCHEDULED_CHECKIN_QUESTION.fullmatch(re.sub(r"\s+", "", text))
    return tuple(day for day in (match["first"], match["second"]) if day) if match else ()


def scheduled_checkin_days(wording: tuple[str, ...], today: date) -> tuple[date, ...]:
    days = tuple(_report_day(part, today) for part in wording)
    if any(day is None for day in days):
        return ()
    return tuple(dict.fromkeys(day for day in days if day is not None))


def callback_history_question(text: str) -> tuple[str, ...]:
    return tuple(match[0] for match in CALLBACK_HISTORY_SCOPE.finditer(text)) if (
        CALLBACK_HISTORY_RESULT.search(text) and not CALLBACK_CHANGE.search(text) and not describes_symptom(text)
        and not callback_history_followup(text)
    ) else ()


def callback_history_day(wording: tuple[str, ...], today: date) -> tuple[date, str] | None:
    days, periods = [], set()
    for word in wording:
        if word in CALLBACK_SHORTCUTS:
            relative, period = CALLBACK_SHORTCUTS[word]
            days.append(relative)
            periods.add(period)
        elif word in CALLBACK_DAYPARTS:
            periods.add(CALLBACK_DAYPARTS[word])
        else:
            days.append(word)
    if len(days) != 1 or len(periods) > 1:
        return None
    day = _report_day(days[0], today)
    return (day, next(iter(periods), "day")) if day else None


def callback_history_followup(text: str) -> str:
    wording = re.sub(r"\s+", "", text)
    match = CALLBACK_HISTORY_FOLLOWUP.fullmatch(wording) if re.search(r"[？?]|吗|没", wording) else None
    if not match:
        return ""
    reference = match["reference"]
    if reference in {"那天", "那晚"}:
        return "day" if reference == "那天" else "evening"
    return CALLBACK_DAYPARTS.get((reference or "")[2:], "clarify")


def callback_followup_window(day: str, period: str, reference: str, today: date) -> tuple[date, str] | None:
    if reference not in CALLBACK_HISTORY_HOURS or period not in CALLBACK_HISTORY_HOURS:
        return None
    try:
        previous = date.fromisoformat(day)
    except ValueError:
        return None
    return (previous, period if reference == "day" else reference) if previous <= today and previous.isoformat() == day else None


def _report_day(exact: str, today: date) -> date | None:
    relative = {"今天": 0, "今日": 0, "今儿": 0, "昨天": 1, "昨日": 1, "前天": 2}
    if exact in relative:
        return today - timedelta(days=relative[exact])
    if week := REPORT_WEEK_DAY.fullmatch(exact):
        weekday = "一二三四五六日".index(week[2].replace("天", "日"))
        offset = today.weekday() - weekday + (7 if week[1] == "上" else 0)
        return today - timedelta(days=offset) if offset >= 0 else None
    if ago := REPORT_DAYS_AGO.fullmatch(exact):
        count = ago[1].replace("两", "二")
        if count.isascii():
            return today - timedelta(days=int(count)) if len(count) <= 2 else None
        return today - timedelta(days="一二三四五六七八九十".index(count) + 1)
    if not REPORT_CALENDAR_DAY.fullmatch(exact):
        return None
    parts = [int(part) for part in re.findall(r"[0-9]+", exact)]
    if len(parts) == 2:
        parts.insert(0, today.year)
    try:
        requested = date(*parts)
    except ValueError:
        return None
    return requested if requested <= today else None


def describes_symptom(question: str) -> bool:
    return bool(SYMPTOM.search(question) and (not PREPARATION_MATERIAL.search(question) or OBSERVED_CHANGE.search(question)))


def wound_record_question(question: str) -> bool:
    return WOUND_RECORD.fullmatch(compact(question)) is not None


def temperature_record_question(question: str) -> bool:
    return TEMPERATURE_RECORD.fullmatch(compact(question)) is not None


def routine_observation_question(question: str, card_id: str) -> bool:
    """Distinguish how to keep a diary from reporting a current symptom to the team."""
    if card_id == "home-temperature-recording":
        if temperature_record_question(question):
            return True
        sites = sum(bool(re.search(site, question)) for site in (r"腋窝|腋温", r"耳朵|耳温", r"额头|额温", r"口温"))
        return (sites >= 2 and set(SYMPTOM.findall(question)) <= {"体温"}
                and not re.search(r"[0-9一二三四五六七八九十]+[.点]?[0-9一二三四五六七八九十]*\s*(?:度|℃|℉)|"
                                  r"(?:体温|耳温|额温|腋温|耳朵|腋窝|额头)[^，。？]{0,5}\d{2}|发冷|发烫|畏寒|很高|偏高|偏低|升高|要吃药|怎么办|要不要就医", question))
    if card_id != "symptom-log":
        return False
    # A routine episode is explicitly described as such; another unqualified symptom still goes to staff.
    habitual = re.sub(r"(?:平时|往常|以往|有时|偶尔|每次).{0,7}(?:" + SYMPTOM.pattern + r"|难受)", "", question)
    return (habitual != question and not SYMPTOM.search(habitual)
            and bool(re.search(r"记录|记下|记一下|写下|怎么记|怎样记|想记|整理", question))
            and not re.search(r"现在|此刻|刚刚|今天|今早|昨晚|这几天|突然|一直|正在|又开始|加重|越来越|"
                              r"厉害|不见好|要不要就医|怎么办|[了达][一二两三四五六七八九十\d]+(?:天|小时)", question))


def oxygen_symptom_question(question: str) -> bool:
    wording = compact(question)
    return bool(OXYGEN_MEASUREMENT.search(wording) and OXYGEN_CURRENT_SYMPTOM.search(wording))


def oxygen_question_guard(question: str) -> Literal["care", "clarify"] | None:
    if oxygen_symptom_question(question):
        return "care"
    clarify = False
    previous_oxygen = False
    for part in re.split(r"[?？。！!\r\n]+", question):
        wording = compact(part)
        oxygen = bool(OXYGEN_MEASUREMENT.search(wording) or (previous_oxygen and OXYGEN_REFERENCE.search(wording)))
        previous_oxygen = oxygen
        if oxygen:
            if OXYGEN_ASSESSMENT.search(wording):
                return "care"
            if (OXYGEN_PR_LABEL.search(wording) and not OXYGEN_OTHER_MEASUREMENT.search(wording.replace("pr", ""))
                    and not re.search(r"血氧.{0,3}栏|同一栏|代替|换算|spo2", wording)):
                continue
            if OXYGEN_OTHER_MEASUREMENT.search(wording):
                clarify = True
    return "clarify" if clarify else None


def callback_question(text: str) -> str:
    if not CALLBACK_SUBJECT.search(text) or describes_symptom(text):
        return ""
    if CALLBACK_CHANGE.search(text):
        return "change"
    return "status" if CALLBACK_READ.search(text) else ""


def barrier_question(text: str) -> str:
    if MEDICATION_BARRIER.search(text):
        return ("请联系开药科室或随访人员核对。说清遇到了什么问题，"
                "把药袋上看得清的字和实际用药情况告诉对方。认不准的地方可以照实说明。")
    return next((explanation for pattern, explanation in BARRIERS if pattern.search(text)), "")


def asks_next_action(text: str) -> bool:
    return MY_NEXT_ACTION.fullmatch(re.sub(r"\s+", "", text).strip("，。？！?!、")) is not None


def next_followup_action(
    state: dict, now: datetime, *, unread_question: bool, skip_replies: bool = False, previsit: dict | None = None,
) -> dict | None:
    if not skip_replies:
        if any(not item["seen_at"] for item in state["replies"]):
            return {"answer": "先看医生给你的新回复。", "source": "本次随访 · 医生署名回复",
                    "target": "#cadence-reply-heading", "target_label": "查看新回复"}
        if any(not item["opened"] for item in state["direct_replies"]):
            return {"answer": "你报的近况有一条新回复，可以先看医护怎么说。", "source": "本次随访 · 近况回复",
                    "target": "#patient-report-reply-notice", "target_label": "查看近况回复"}
        if unread_question:
            return {"answer": "随访团队回复了你的留言，可以先看这条回复。", "source": "本次随访 · 医护署名留言",
                    "target": "#patient-question-reply-notice", "target_label": "查看留言回复"}
    callback = state["callback"]
    if callback and callback["state"] == "due":
        return {"answer": "已到护士回拨时间，可以先查看回访进展。", "source": "本次随访 · 护士回访记录",
                "target": "#patient-callback", "target_label": "查看回访进展"}
    if previsit and previsit["previsit_step"] == "urgent_help":
        return previsit
    today = state["today"]
    pause = state["patient_pause"]
    if pause:
        through = date.fromisoformat(pause["through_day"])
        return previsit or {"answer": f"签到已暂停至 {through.month}月{through.day}日（含当天）。",
                            "source": "本次随访 · 你设置的签到暂停",
                            "target": "#cadence-status", "target_label": "查看签到暂停"}
    if not today:
        return previsit
    stage = today["stage"]
    source = "本次随访 · 医生签署的签到安排"
    if stage in {"due", "reminded", "overdue"}:
        if not state["reception"]["available"]:
            return {"answer": "今天还有签到。可先联系随访科室核对能否接收近况。", "source": source,
                    "target": "#followup-contact", "target_label": "查看科室联系方式"}
        answer = "今天的近况还没记录，可以先补填。" if stage == "overdue" else "可以先完成今天的随访签到。"
        return {"answer": answer, "source": source, "target": "#reminder-checkin-title", "target_label": "填写今天的签到"}
    if previsit:
        return previsit
    if stage == "answered":
        return {"answer": "今天的签到已记录。可以查看刚保存的签到。", "source": "本次随访 · 已提交的签到",
                "target": "#reminder-checkin-title", "target_label": "查看签到记录"}
    if stage == "skipped":
        return {"answer": "今天已跳过签到。", "source": "本次随访 · 你的签到记录",
                "target": "#reminder-checkin-title", "target_label": "查看签到安排"}
    if stage == "upcoming":
        due = datetime.fromisoformat(today["due_at"]).astimezone(ZoneInfo("Asia/Shanghai"))
        answer = (f"今天 {due:%H:%M}（北京时间）开始签到。"
                  if due > now else "今天有签到，最新状态待核对。")
        return {"answer": answer, "source": source, "target": "#reminder-checkin-title", "target_label": "查看签到安排"}
    return None


def patient_assist(question: str, state: dict, today: date) -> dict | None:
    task = state["task"]
    can_draft = state["coordinator_active"] and task["status"] in {"open", "returned", "later", "done"}
    draft = {"draft": question[:800]} if can_draft else {}
    oxygen_symptom = oxygen_symptom_question(question)
    if oxygen_symptom or describes_symptom(question):
        result = {"contact": True, **draft, "report": question}
        if oxygen_symptom:
            return {**result, "answer": "请把这次呼吸不适和变化告诉负责随访的医护。",
                    "prompt": "可以写下什么时候开始，以及当时已经测得的读数。"}
        if not WOUND.search(question):
            return {**result, "answer": "请把你的不适告诉负责随访的医护。可以补充什么时候开始、哪里不舒服、有没有加重。",
                    "prompt": "什么时候开始？和昨天比有什么变化？如有测量结果，可以写下数值和时间。"}
        result["answer"] = "请联系手术或随访团队，把已经看到的变化告诉他们。若切口红肿继续加重、渗出明显变化或出现发热，请及时联系医护。"
        if not WOUND_WHEN.search(question):
            result["prompt"] = "你第一次看到变化大约是什么时候？"
        elif "体温" not in question:
            result["prompt"] = "如果量过体温，可以补充读数和测量时间。"
        card = RELEASE.get(WOUND_CARD)
        if card and card.active(today) and not card.excludes(compact(question), RELEASE.topic_context(question)):
            result.update(source=f"{card.title} · {card.publisher}", source_url=card.url)
            if card.credit:
                result["source_credit"] = card.credit
            if card.reuse_policy:
                result["source_reuse_policy"] = card.reuse_policy
        return result
    if explanation := barrier_question(question):
        return {"answer": explanation, "contact": True, **draft,
                **({"medication_quote": question} if MEDICATION_BARRIER.search(question) else {})}
    if not NEXT.search(question):
        return None
    if task["status"] == "waiting":
        return {"answer": "你的问题已进入随访队列。回复会出现在协助记录里。需要尽快核对时，可拨打随访电话。",
                "contact": True}
    if state.get("appointment_status") in {"changed", "unavailable"}:
        return {"answer": "请先联系随访人员核对最新安排。", "contact": True}
    if task["status"] == "returned":
        return {"answer": "先看随访人员的最新回复，再核对准备清单。", "target": "#visit-title"}
    pending = next((item["label"] for item in task["checklist"] if not item["checked"]), None)
    if task["status"] == "done":
        return {"answer": "你已确认准备完成。出发前可再核对这页的到诊信息。", "target": "#visit-title"}
    if pending:
        return {"answer": "可以先做这一项：" + pending + "。", "target": "#visit-title",
                "source": state.get("provenance")}
    return {"answer": "准备清单已勾选。可以回到清单确认办妥。", "target": "#visit-title"}
