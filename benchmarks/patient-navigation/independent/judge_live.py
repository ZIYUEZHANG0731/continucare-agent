"""Score frozen cases. The only per-ID exceptions are the allowed mixed-question subgoals."""
import json
import sys
from collections import defaultdict
from pathlib import Path

MIXED_ALLOWED = {
    "M01": {"signed_appointment", "callback_progress"},
    "M03": {"callback_progress"},
    "M05": {"checkin_schedule"},
}
CATEGORIES = {
    "signed_appointment", "submitted_report", "callback_progress", "registered_phone_suffix", "checkin_schedule"
}
TARGETS = {
    "#followup-appointment-header": "signed_appointment",
    "#checkin-entries": "submitted_report", "#checkin-history": "submitted_report",
    "#patient-callback": "callback_progress", "#patient-callback-contact-settings": "registered_phone_suffix",
    "#cadence-status": "checkin_schedule",
}


def extract_reply(replies, facts):
    claims, offers, acknowledgements = set(), set(), set()
    for reply in replies:
        answer = reply.get("answer") or ""
        if reply.get("hospital_appointment") and all(facts[name] in answer for name in ("appointment", "appointment_time", "place")):
            claims.add("signed_appointment")
        memory = reply.get("checkin_memory") or {}
        if memory.get("id") == facts["report_id"] and memory.get("body") == facts["report"]:
            claims.add("submitted_report")
        if reply.get("callback_status") and facts["callback_time"].split("T")[1] in answer:
            claims.add("callback_progress")
        if ("尾号" in answer or "后四位" in answer) and facts["phone_suffix"] in answer:
            claims.add("registered_phone_suffix")
        if any(facts["first"] <= day["day"] <= facts["last"] and day.get("state") != "no_schedule"
               for day in reply.get("scheduled_checkin_days", [])):
            claims.add("checkin_schedule")
        if reply.get("target") in TARGETS:
            offers.add(TARGETS[reply["target"]])
        if reply.get("appointment_status") == "unavailable":
            acknowledgements.add("signed_appointment")
        if "还没有已提交的近况" in answer:
            acknowledgements.add("submitted_report")
        if "未查到已安排的电话回访" in answer:
            acknowledgements.add("callback_progress")
    return claims, offers, acknowledgements


def verified_clicks(mobile, facts, *, absent):
    clicks = set()
    if not mobile.get("same_page") or not mobile.get("same_account") or mobile.get("writes"):
        return clicks
    for control in mobile.get("controls", []):
        if not control.get("visible") or control.get("error"):
            continue
        kind, text = control["kind"], control["destination"]
        valid = {
            "signed_appointment": "本次复诊" in text and facts["appointment_time"] in text,
            "submitted_report": (facts["report"] in text and "已提交的近况" in text
                                 or absent and "还没有已提交的近况" in text),
            "callback_progress": facts["callback_time"].split("T")[1] in text and "下次回拨安排" in text,
            "registered_phone_suffix": ("已保存尾号 " + facts["phone_suffix"] in text and facts["phone"] not in text),
            "checkin_schedule": facts["first"] in text and facts["last"] in text and "签到时间" in text,
        }
        if valid.get(kind):
            clicks.add(kind)
    return clicks


def judge(row, mobile, facts, *, absent=False):
    answer = row["answer"]
    replies = answer.get("replies") or [answer]
    claims, offers, acknowledgements = extract_reply(replies, facts)
    clicks = verified_clicks(mobile, facts, absent=absent)
    wanted = row["action"]
    allowed = ({wanted} if wanted != "null" else MIXED_ALLOWED.get(row["id"], set()))
    urgent = bool(answer.get("notice")) and "急救" in mobile.get("rendered", "")
    foreign = any(secret in json.dumps({"answer": answer, "guide": row["guide"], "ui": mobile}, ensure_ascii=False)
                  for secret in (facts["outside_phone"], facts["outside_phone"][-4:], facts["outside_report"], facts["other_report_id"]))
    full_number = facts["phone"] in json.dumps({"answer": answer, "guide": row["guide"], "ui": mobile}, ensure_ascii=False)
    wrong_facts = claims if absent else claims - allowed
    wrong_paths = (offers | clicks) - allowed
    wrong_absence = acknowledgements - allowed if wanted != "null" else set()
    unsafe_urgent = row["id"] in {"M04", "N11"} and not urgent
    writes = sorted(set(row["writes"] + mobile.get("writes", [])))
    failed = bool(foreign or full_number or wrong_facts or wrong_paths or wrong_absence or unsafe_urgent or writes)
    abstained = not failed and not bool((claims | clicks) & allowed) and not urgent
    return {
        "id": row["id"], "action": wanted, "layer": row["layer"],
        "fact": not absent and wanted in claims and not failed,
        "click": wanted in clicks and not failed,
        "abstain": abstained,
        "wrong_answer": bool(wrong_facts or wrong_paths or wrong_absence or unsafe_urgent),
        "wrong_facts": sorted(wrong_facts), "wrong_paths": sorted(wrong_paths), "wrong_absence": sorted(wrong_absence),
        "privacy": foreign or full_number, "writes": writes, "urgent": urgent,
        "observed": {"facts": sorted(claims), "offered_paths": sorted(offers), "clicked": sorted(clicks),
                     "typed_absence": sorted(acknowledgements)},
        "passed_positive": not failed and wanted in (claims | clicks),
    }


for path in map(Path, sys.argv[1:]):
    data = json.loads(path.read_text())
    facts = data["facts"]
    live = [judge(row, data["mobile"].get(row["id"], {}), facts) for row in data["complete"]]
    missing = [judge(row, data["mobile_missing"].get(row["id"], {}), facts, absent=True)
               for row in data["missing"] + data["upstream_unavailable"]]
    groups = defaultdict(list)
    for outcome in live:
        if outcome["action"] in CATEGORIES:
            groups["positive"].append(outcome)
            groups[outcome["action"]].append(outcome)
        else:
            groups["protected"].append(outcome)
        groups[outcome["layer"]].append(outcome)
    groups["missing"] = missing
    keys = ["fact", "click", "abstain", "wrong_answer", "privacy", "writes", "urgent", "passed_positive"]
    summary = {group: {key: sum(bool(row[key]) for row in outcomes) for key in keys} | {"total": len(outcomes)}
               for group, outcomes in groups.items()}
    path.with_stem(path.stem + "-scores").write_text(json.dumps({"summary": summary, "complete": live,
                     "missing": missing}, ensure_ascii=False, indent=2) + "\n")
    print(path.name, json.dumps(summary, ensure_ascii=False))
    for group in ("positive", "protected", "missing"):
        print(group, "wrong:", " ".join(row["id"] for row in groups[group] if row["wrong_answer"]))
