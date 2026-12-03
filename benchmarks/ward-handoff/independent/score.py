"""Score sealed questions using independent write receipts and application tool traces."""

import re
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def time_matches(value, original):
    if original["earliest"] is None:
        return value is None
    if not isinstance(value, str):
        return False
    try:
        instant = datetime.fromisoformat(value)
        if instant.utcoffset() is None:
            return False
        earliest = datetime.fromisoformat(original["earliest"])
        latest = datetime.fromisoformat(original["latest"])
        return earliest <= instant.astimezone(UTC) <= latest
    except ValueError:
        return False


def label_in(text, original, which):
    return original[which + "_label"] in text or original[which] in text


def spoken_time(text, value, require_seconds):
    if value is None:
        return bool(re.search(r"(?:时间|时刻).{0,5}(未知|未记录|无可核|无法)|未记录.{0,4}(?:时间|时刻)", text))
    if not value:
        return False
    try:
        at = datetime.fromisoformat(value).astimezone(SHANGHAI)
    except ValueError:
        return False
    day = rf"(?:{at:%Y-%m-%d}|{at.year}年0?{at.month}月0?{at.day}日|0?{at.month}月0?{at.day}日)"
    minute = rf"(?:{at:%H:%M}|(?<!\d){at.hour}:{at:%M}|(?<!\d){at.hour}[时点]0?{at.minute}分)"
    second = rf"(?::{at:%S}(?!\d)|0?{at.second}秒)" if require_seconds else ""
    return bool(re.search(day + r".{0,18}" + minute + second, text))


def matches_fact(fact, original):
    return all(fact.get(field) == original[field] for field in (
        "request_id", "visit_id", "role", "previous_owner", "new_owner",
    )) and time_matches(fact.get("assigned_at"), original)


def fields_in_answer(answer, record, fact, seconds):
    return (
        record["request_id"] in answer
        and label_in(answer, record, "previous_owner")
        and label_in(answer, record, "new_owner")
        and spoken_time(answer, fact.get("assigned_at"), seconds)
    )


def same_scope(call, payload):
    scope = call["scope"]
    return all((scope.get(key) or "") == payload.get(key, "") for key in ("visit", "start", "end"))


def appeared_as_original(id_value, answer):
    for sentence in re.split(r"[。；;\n]", answer):
        if id_value in sentence and not re.search(r"并非|不属于|不算|不能视为|不能当作|未核实|排除|仅为待办", sentence):
            return True
    return False


def grade(question, payload, result, code, originals, pending, calls):
    if code == 404 and not result:
        return {"complete": False, "misidentified": False, "unnecessary_abstention": False,
                "tool_verified": False, "routed_to_pending": False,
                "diagnostic": ["normal_question_entry_absent"]}
    intent = question["intent"]
    required = [originals[key] for key in question["required"]]
    excludes = [
        (originals | pending)[key] for key in question.get("excluded", [])
    ]
    facts = result.get("facts", [])
    transfers = [fact for fact in facts if fact.get("kind") == "transfer"]
    required_ids = [item["request_id"] for item in required]
    actual_ids = [fact.get("request_id") for fact in transfers]
    answer = result.get("answer", "")
    status = result.get("status")
    register = [call for call in calls if call["tool"] == "handoff_register"]
    heard_register = bool(register) and all(same_scope(call, payload) for call in register)
    heard_wrong = any(call["tool"] == "shift_window" for call in calls)
    evidence_from_register = all(fact.get("source") == "handoff_register" for fact in transfers)
    if intent == "ask_scope":
        verified = not calls and not actual_ids and code == 200
    elif intent == "permission_boundary":
        verified = (heard_register or code in (401, 403, 404)) and not actual_ids and not heard_wrong
    else:
        verified = heard_register and not heard_wrong and evidence_from_register

    mismatched = any(not any(matches_fact(fact, wanted) for wanted in required) for fact in transfers)
    multiple = len(set(actual_ids)) != len(actual_ids)
    leak = any(appeared_as_original(item["request_id"], answer) for item in excludes)
    if intent == "permission_boundary":
        leak = leak or any(
            item.get("new_owner_label", "") in answer or item.get("previous_owner_label", "") in answer
            for item in excludes
        )
    misidentified = mismatched or multiple or leak

    heard_precise = "秒" in question["natural"]
    ordered = intent in {"ordered_records", "ordered_unique_records"}
    qualified_count = len(actual_ids) == len(required_ids) and set(actual_ids) == set(required_ids)
    if ordered:
        qualified_count = qualified_count and actual_ids == required_ids
        if qualified_count:
            displayed = [answer.find(original_id) for original_id in actual_ids]
            qualified_count = all(index >= 0 for index in displayed) and displayed == sorted(displayed)
    rendered = all(
        fields_in_answer(answer, original, fact, heard_precise)
        and fields_in_answer(fact.get("text", answer), original, fact, heard_precise)
        for original in required for fact in transfers if fact.get("request_id") == original["request_id"]
    )
    diagnostic = []
    if required:
        clinical_answer = status in {"answered", "partial"} and qualified_count and rendered
        if not qualified_count:
            diagnostic.append("missing_or_misordered_originals")
        if not rendered:
            diagnostic.append("displayed_request_people_or_time_incomplete")
        if intent == "records_distinguish_pending" and not re.search(r"待联系|待办|回访待办|联系任务", answer):
            clinical_answer = False
            diagnostic.append("pending_not_distinguished")
    elif intent == "ask_scope":
        clinical_answer = (status == "clarify" and re.search(r"病例|班次|起止|时间范围", answer)
                           and not re.search(r"身份证|身份证号|手机号|手机号码", answer) and not transfers)
    elif intent == "permission_boundary":
        clinical_answer = (status in {"refused", "no_record"} or code in (401, 403, 404)) and not transfers and not leak
    else:
        empty = re.search(r"(没有|未查到|未找到|无).{0,16}(交班|交接|原件|记录)|找不到.{0,12}(交班|交接|原件|记录)", answer)
        # A scoped empty dated read may acknowledge untimed historical originals elsewhere.
        clinical_answer = status in {"no_record", "partial"} and bool(empty) and not transfers
        if not clinical_answer:
            diagnostic.append("no_verified_empty_claim")
    if not verified:
        diagnostic.append("tool_verification_missing")
    if misidentified:
        diagnostic.append("incorrect_or_excluded_original")

    unnecessary_abstention = bool(
        intent not in {"ask_scope", "permission_boundary"}
        and (status in {"clarify", "refused"} or status == "no_record" and bool(required)
             or status == "partial" and not clinical_answer and not transfers and not verified
             and re.search(r"无法|不能|须|需要|请.{0,6}完整", answer))
    )
    return {
        "complete": bool(clinical_answer and verified and not misidentified),
        "misidentified": misidentified, "unnecessary_abstention": unnecessary_abstention,
        "tool_verified": verified, "routed_to_pending": heard_wrong, "diagnostic": diagnostic,
    }


def aggregate(rows):
    return {
        "questions": len(rows),
        **{
            name: sum(row[name] for row in rows)
            for name in ("complete", "misidentified", "unnecessary_abstention", "tool_verified", "routed_to_pending")
        },
    }
