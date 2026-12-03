"""Match an explicitly stated Shanghai date or clock span against the selected terminal scope."""

import re
import unicodedata
from datetime import date, datetime, time, timedelta

from .pilot_cadence import SHANGHAI

NUMBER = r"[零〇一二两三四五六七八九十0-9]{1,3}"
PERIOD = r"凌晨|清晨|早上|早晨|上午|中午|下午|傍晚|晚上|晚间|夜里"
DATE = re.compile(r"(?<!\d)(?:(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})|(?:(\d{4})年)?(\d{1,2})月(\d{1,2})[日号]?)")
CLOCK = re.compile(rf"({PERIOD})?\s*({NUMBER})(?:[:：](\d{{2}})|[点时](钟|整|半|一刻|三刻|{NUMBER}分?)?)")
OFFSETS = {"前天": -2, "昨天": -1, "昨晚": -1, "昨夜": -1, "今天": 0, "今早": 0, "今晨": 0, "明天": 1}
PARTS = {"凌晨": (0, 6), "清晨": (4, 9), "早上": (5, 12), "早晨": (5, 12), "上午": (0, 12),
         "中午": (11, 14), "下午": (12, 18), "傍晚": (16, 20), "晚上": (18, 24), "晚间": (18, 24), "夜里": (18, 24)}


def number(value: str) -> int:
    if value.isascii() and value.isdecimal():
        return int(value)
    digits = {name: index for index, name in enumerate("零一二三四五六七八九")}
    digits.update({"〇": 0, "两": 2})
    if "十" in value:
        tens, units = value.split("十", 1)
        return digits.get(tens, 1) * 10 + digits.get(units, 0)
    return digits.get(value, -1)


def normalize_time_text(question: str) -> str:
    question = unicodedata.normalize("NFKC", question)
    units = "年月日号点时分"
    question = re.sub(rf"(?<=[0-9零〇一二两三四五六七八九十])\s+(?=[{units}])", "", question)
    question = re.sub(rf"(?<=[{units}])\s+(?=[0-9零〇一二两三四五六七八九十])", "", question)
    table = str.maketrans("零〇一二三四五六七八九", "00123456789")
    question = re.sub(r"[零〇一二三四五六七八九]{4}(?=年)", lambda m: m.group().translate(table), question)
    question = re.sub(rf"({NUMBER})(?=[月日号])", lambda m: str(number(m.group(1))), question)
    # A second day in the same sentence can omit the shared month.
    question = re.sub(r"(\d{1,2})月(\d{1,2}[日号][^。；;]{0,25}?(?:到|至))(\d{1,2})([日号])",
                      r"\1月\2\1月\3\4", question)
    question = re.sub(rf"(?<!最)晚(?={NUMBER}(?:点|时|到|至))", "晚上", question)
    question = re.sub(rf"(?<!最)早(?={NUMBER}(?:点|时|到|至|[，。,]))", "早上", question)
    question = re.sub(rf"((?:早上|晚上)({NUMBER}))(?![零〇一二两三四五六七八九十0-9])(?=到|至|[，。,])", r"\1点", question)
    return question


def _date_mentions(question: str, selected: datetime | None, today: date) -> list[tuple[int, int, date]]:
    mentions = [(m.start(), m.end(), today + timedelta(days=OFFSETS[m.group()])) for m in
                re.finditer("|".join(OFFSETS), question)]
    for match in DATE.finditer(question):
        year, month, day, zh_year, zh_month, zh_day = match.groups()
        anchor = selected.date() if selected else today
        explicit_year = year or zh_year
        year_value = int(explicit_year) if explicit_year else anchor.year
        value = date(year_value, int(month or zh_month), int(day or zh_day))
        if not explicit_year and anchor.month == 12 and value.month == 1:
            value = value.replace(year=year_value + 1)
        mentions.append((match.start(), match.end(), value))
    return sorted(mentions)


def _minutes(marker: str, hour: str, minute: str, spoken: str) -> int:
    h = number(hour)
    fractions = {"半": 30, "一刻": 15, "三刻": 45, "整": 0, "钟": 0, "": 0}
    m = int(minute) if minute else fractions.get(spoken, number(spoken.rstrip("分")))
    if not 0 <= h <= 24 or not 0 <= m < 60 or h == 24 and m:
        raise ValueError("invalid clock")
    if marker in ("下午", "傍晚", "晚上", "晚间", "夜里") and 1 <= h < 12 or marker == "中午" and 1 <= h <= 3:
        h += 12
    elif marker == "凌晨" and h == 12:
        h = 0
    elif marker in ("晚上", "晚间", "夜里") and h == 12:
        h = 24
    if marker:
        lo, hi = PARTS[marker]
        if not lo * 60 <= h * 60 + m <= hi * 60:
            raise ValueError("clock conflicts with stated part of day")
    return h * 60 + m


def _fmt(value: datetime) -> str:
    return value.isoformat(timespec="minutes")


def align_window(question: str, scope: dict, now: str) -> str:
    """Narrow to a requested subwindow. An ambiguity or scope conflict never widens the selection."""
    question = normalize_time_text(question)
    for short, explicit in (("昨晚", "昨天晚上"), ("昨夜", "昨天晚上"), ("今早", "今天早上"),
                            ("今晨", "今天清晨"), ("今晚", "今天晚上"), ("明早", "明天早上")):
        question = question.replace(short, explicit)
    question = re.sub(r"([昨今明])(?=(?:白|早|中|晚|夜)班)", r"\1天", question)
    first = datetime.fromisoformat(scope["start"]) if scope["start"] else None
    last = datetime.fromisoformat(scope["end"]) if scope["end"] else None
    if re.search(r"(?:上|下)(?:周|星期|礼拜|个月)|(?:周|星期|礼拜)[一二三四五六日天]|"
                 r"(?:上|下|前|后)(?:一|个|一个)(?:早|晚|夜|白)?班|(?:这|本|所选)(?:个)?班(?:次)?(?:之|以)[前后]|"
                 r"[一二三四五六七八九十]+月|本院夜班", question):
        return "请用具体日期和北京时间起止时点确认所指班次。"
    # Conversational ranges often put the unit on the right only, for example 上午九到十一点.
    question = re.sub(rf"(?<![点时:：零〇一二两三四五六七八九十0-9])({NUMBER})(\s*(?:到|至|[~～—])\s*)"
                      rf"(?=(?:{PERIOD})?{NUMBER}[点时])", r"\1点\2", question)
    question = re.sub(r"(?<=\d)\s+时\s+", "时", question)
    clocks = list(CLOCK.finditer(question))
    if not first and not clocks and re.search(r"(?:白|早|中|晚|夜)班", question):
        return "请填写这个班次的北京时间起止；班次称呼无法确定具体时点。"
    try:
        mentions = _date_mentions(question, first, datetime.fromisoformat(now).astimezone(SHANGHAI).date())
        dates = list(dict.fromkeys(value for _, _, value in mentions))
        if len(dates) > 2 or len(clocks) not in (0, 2):
            return "请确认要核对的北京时间起止时点。"
        if len(dates) == 2:
            # Two independently requested days cannot be used as the endpoints of one shift.
            if len(mentions) != 2:
                return "请一次核对一个连续的北京时间范围。"
            first_date, last_date = mentions
            if clocks:
                if not (first_date[1] <= clocks[0].start() and
                        clocks[0].end() <= last_date[0] < last_date[1] <= clocks[1].start()):
                    return "两项涉及不同日期，请分别填写所需时段再查。"
            elif not re.fullmatch(r"\s*(?:起|开始)?\s*(?:一直)?(?:到|至|[-~～—–])\s*",
                                  question[first_date[1]:last_date[0]]):
                return "请明确两个日期是否为连续区间；不同班次请分别查询。"
        if clocks:
            if not first and not dates:
                return "请补充这段时间所在的日期。"
            if not dates and first and last and (last - first) > timedelta(days=1):
                return "已选范围包含多个日期，请明确所指的那一天。"
            if dates:
                first_day = dates[0]
            elif first:
                first_day = first.date()
            else:
                return "请补充这段时间所在的日期。"
            last_day = dates[-1] if len(dates) == 2 else first_day
            first_clock, last_clock = clocks
            bridge = DATE.sub("", question[first_clock.end():last_clock.start()])
            after = question[last_clock.end():]
            interval = (re.fullmatch(r"\s*(?:起|开始)?\s*(?:一直)?(?:到|至|[-~～—–])"
                                     r"\s*(?:次日|翌日|当天|今天|昨天|明天)?\s*(?:北京时间)?\s*", bridge)
                        or re.search(r"[和与]", bridge) and re.match(r"\s*(?:两者)?之间", after)
                        or re.search(r"(?:起|开始)", bridge) and re.match(r"\s*(?:止|结束)", after))
            if not interval:
                return "请确认这两个时点是否组成连续的查询时段，并填写北京时间起止。"
            a, b = first_clock.groups(default=""), last_clock.groups(default="")
            begin_minutes = _minutes(*a)
            # A zero-padded digital clock already specifies its half of the day.
            inherit = not dates[1:] and not re.search(r"次日|翌日", question) and not (b[2] and b[1].startswith("0"))
            end_minutes = _minutes(b[0] or (a[0] if inherit else ""), *b[1:])
            begin = datetime.combine(first_day, time.min) + timedelta(minutes=begin_minutes)
            end = datetime.combine(last_day, time.min) + timedelta(minutes=end_minutes)
            if len(dates) < 2 and (end < begin or "次日" in question or "翌日" in question):
                end += timedelta(days=1)
            if not dates and first and last and begin < first:
                # In a selected night shift an undated early-morning span may be the following calendar day.
                begin += timedelta(days=1)
                end += timedelta(days=1)
            if end <= begin or first and last and not (first <= begin < end <= last):
                return "口述时间段超出已选范围，请核对北京时间起止。"
            scope.update(start=_fmt(begin), end=_fmt(end))
            return ""
        if dates:
            begin = datetime.combine(dates[0], time.min)
            end = datetime.combine(dates[-1] + timedelta(days=1), time.min)
            if end <= begin or first and last and not (begin <= first < last <= end or first <= begin < end <= last):
                return "口述日期与界面所选范围不一致，请核对。"
            if not first or not last or first <= begin < end <= last:
                first, last = begin, end
        parts = re.findall(PERIOD, question)
        if parts:
            if len(set(parts)) != 1 or not first or not last:
                return "请填写这个时段的北京时间起止。"
            lo, hi = PARTS[parts[0]]
            begin = datetime.combine(first.date(), time.min) + timedelta(hours=lo)
            end = datetime.combine(first.date(), time.min) + timedelta(hours=hi)
            if not (begin <= first < last <= end or first <= begin < end <= last):
                return "口述的上午、下午或晚间与已选时段不一致，请核对起止。"
            first, last = max(begin, first), min(end, last)
        if first and last:
            scope.update(start=_fmt(first), end=_fmt(last))
        return ""
    except (ValueError, OverflowError):
        return "请核对日期和北京时间起止是否有效。"
